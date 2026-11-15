//! Triggers: start work on their own when something happens, by creating a ticket
//! (which then goes through the normal pipeline: triage, agent, PR, CI, merge).
//!
//! `repo_push`: every sync compares the head of the watched branch with the last commit
//! handled (one cheap REST call, no LLM). Once the branch has been quiet for `debounce`,
//! the change is diffed; if it touches `paths`, a ticket is created on `target_repo`
//! with the commits, files and diff. While that ticket has not started, newer changes
//! are added to it as comments instead of opening another one.
//!
//! State lives in the `meta` table: `trigger:<name>:<repo>@<branch>:last` (last commit
//! handled) and `...:seen` ("<sha>|<unix ts>", when the current head was first seen).

use crate::agents::{glob_match, parse_duration, Trigger};
use crate::app::App;
use crate::engine::{self, NewTicket};
use crate::github::Github;
use crate::model::*;
use anyhow::Result;

/// Marker put in the body of tickets created by a trigger.
pub fn marker(name: &str) -> String {
    format!("<!-- maestro-trigger:{name} -->")
}

pub fn is_trigger_ticket(t: &Ticket) -> bool {
    t.body.contains("<!-- maestro-trigger:")
}

const MAX_DIFF: usize = 30_000;

pub async fn run(app: &App, gh: &Github) {
    for t in app.lib.triggers().into_iter().filter(|t| t.meta.enabled && t.meta.on == "repo_push") {
        let err_key = format!("trigger:{}:error", t.meta.name);
        match repo_push(app, gh, &t).await {
            Ok(()) => {
                if app.db.meta(&err_key).is_some_and(|e| !e.is_empty()) {
                    app.db.set_meta(&err_key, "");
                }
            }
            Err(e) => {
                // notify once per distinct error, not on every sync
                let msg = format!("{e:#}");
                if app.db.meta(&err_key).as_deref() != Some(msg.as_str()) {
                    app.db.set_meta(&err_key, &msg);
                    app.notice("warn", format!("trigger {}: {msg}", t.meta.name));
                }
            }
        }
    }
}

/// Repositories the active project works on: triggers targeting another project wait
/// (their state is kept, they fire when that project is active again).
fn project_repos(app: &App, s: &Settings) -> Vec<String> {
    let mut v = if s.repo_mode() { s.repo_list() } else { s.default_repo().into_iter().collect() };
    v.extend(app.db.tickets().into_iter().map(|t| t.repo));
    v
}

async fn repo_push(app: &App, gh: &Github, t: &Trigger) -> Result<()> {
    let s = app.db.settings();
    let m = &t.meta;
    let Some(target) = Some(m.target_repo.trim().to_string()).filter(|r| r.contains('/')).or_else(|| s.default_repo()) else {
        return Ok(());
    };
    if !project_repos(app, &s).iter().any(|r| r.eq_ignore_ascii_case(&target)) {
        return Ok(());
    }
    let branch = if m.branch.trim().is_empty() { gh.default_branch(&m.repo).await? } else { m.branch.trim().to_string() };
    let key = format!("trigger:{}:{}@{branch}", m.name, m.repo.to_lowercase());
    let head = gh.branch_head(&m.repo, &branch).await?;
    let Some(last) = app.db.meta(&format!("{key}:last")) else {
        // first run: start watching from here, do not replay history
        app.db.set_meta(&format!("{key}:last"), &head);
        app.notice("info", format!("trigger {}: watching {}@{branch} from {}", m.name, m.repo, short(&head)));
        return Ok(());
    };
    if last == head {
        return Ok(());
    }

    // debounce: wait until the head has not moved for `debounce`
    let now = chrono::Utc::now().timestamp();
    let wait = parse_duration(&m.debounce).unwrap_or(0);
    let seen = app.db.meta(&format!("{key}:seen")).unwrap_or_default();
    let (seen_sha, seen_at) = seen.split_once('|').map(|(a, b)| (a.to_string(), b.parse().unwrap_or(now))).unwrap_or_default();
    if seen_sha != head {
        app.db.set_meta(&format!("{key}:seen"), &format!("{head}|{now}"));
        if wait > 0 {
            return Ok(());
        }
    } else if now - seen_at < wait {
        return Ok(());
    }

    let (commits, files) = match gh.compare(&m.repo, &last, &head).await {
        Ok(c) => c,
        Err(e) if e.to_string().contains("404") => {
            // history rewritten (force push): restart from the current head
            app.db.set_meta(&format!("{key}:last"), &head);
            app.notice("warn", format!("trigger {}: {} is not reachable from {}@{branch} anymore (force push?), now watching from {}", m.name, short(&last), m.repo, short(&head)));
            return Ok(());
        }
        Err(e) => return Err(e),
    };
    let matched: Vec<&(String, String)> = files.iter().filter(|(p, _)| m.paths.is_empty() || m.paths.iter().any(|g| glob_match(g.trim(), p))).collect();
    if !matched.is_empty() {
        fire(app, gh, t, &target, &branch, &last, &head, &commits, &matched).await?;
    } else {
        tracing::info!("trigger {}: {}..{} touches none of its paths", m.name, short(&last), short(&head));
    }
    app.db.set_meta(&format!("{key}:last"), &head);
    Ok(())
}

#[allow(clippy::too_many_arguments)]
async fn fire(app: &App, gh: &Github, t: &Trigger, target: &str, branch: &str, from: &str, to: &str, commits: &[(String, String)], files: &[&(String, String)]) -> Result<()> {
    let m = &t.meta;
    let vars = Vars::new(&m.repo, branch, from, to, commits, files);
    let mark = marker(&m.name);
    // A ticket from this trigger that has not started yet: add the new changes to it.
    let pending = app.db.tickets().into_iter().find(|x| {
        x.repo.eq_ignore_ascii_case(target) && x.body.contains(&mark) && matches!(x.state, State::Backlog | State::Triage | State::Ready | State::Blocked)
    });
    if let Some(x) = pending {
        let body = format!(
            "🔔 **Maestro trigger `{}`** — more changes on `{}@{branch}` since this ticket was created: {} ({})\n\n### Commits\n{}\n\n### Files\n{}\n\n### Diff\n{}",
            m.name, m.repo, vars.range, vars.compare_url, vars.commits, vars.files, vars.diff_capped(20_000)
        );
        gh.comment(&x.repo, x.number, &body).await?;
        app.notice("info", format!("trigger {}: {} added to #{}", m.name, vars.range, x.number));
        return Ok(());
    }
    let title = if m.title.trim().is_empty() { format!("[{}] {}", m.name, vars.range) } else { vars.render(&m.title) };
    let body = format!("{}\n\n{mark}", vars.render(&t.prompt));
    let ticket = engine::create_one(
        app,
        gh,
        NewTicket {
            repo: target.to_string(),
            title,
            body,
            assignee: Some(m.assignee.clone()).filter(|a| !a.is_empty()),
            helpers: m.helpers.clone(),
            deps: vec![],
            related: None,
            start: true,
            created_by: format!("trigger `{}`", m.name),
        },
    )
    .await?;
    app.notice("info", format!("trigger {}: {} → ticket #{}", m.name, vars.range, ticket.number));
    Ok(())
}

fn short(sha: &str) -> &str {
    &sha[..sha.len().min(7)]
}

struct Vars {
    repo: String,
    branch: String,
    from: String,
    to: String,
    range: String,
    compare_url: String,
    commits: String,
    files: String,
    diff: String,
}

impl Vars {
    fn new(repo: &str, branch: &str, from: &str, to: &str, commits: &[(String, String)], files: &[&(String, String)]) -> Vars {
        let diff = files
            .iter()
            .filter(|(_, p)| !p.is_empty())
            .map(|(f, p)| format!("#### `{f}`\n```diff\n{p}\n```"))
            .collect::<Vec<_>>()
            .join("\n");
        Vars {
            repo: repo.into(),
            branch: branch.into(),
            from: short(from).into(),
            to: short(to).into(),
            range: format!("{}..{}", short(from), short(to)),
            compare_url: format!("https://github.com/{repo}/compare/{from}...{to}"),
            commits: commits.iter().map(|(s, msg)| format!("- `{}` {msg}", short(s))).collect::<Vec<_>>().join("\n"),
            files: files.iter().map(|(f, _)| format!("- `{f}`")).collect::<Vec<_>>().join("\n"),
            diff: if diff.is_empty() { "(no textual diff)".into() } else { diff },
        }
    }

    fn diff_capped(&self, max: usize) -> String {
        if self.diff.len() <= max {
            return self.diff.clone();
        }
        let mut i = max;
        while !self.diff.is_char_boundary(i) {
            i -= 1;
        }
        format!("{}\n```\n\n… diff truncated, see the compare link.", &self.diff[..i])
    }

    fn render(&self, tpl: &str) -> String {
        tpl.replace("{{repo}}", &self.repo)
            .replace("{{branch}}", &self.branch)
            .replace("{{from}}", &self.from)
            .replace("{{to}}", &self.to)
            .replace("{{range}}", &self.range)
            .replace("{{compare_url}}", &self.compare_url)
            .replace("{{commits}}", &self.commits)
            .replace("{{files}}", &self.files)
            .replace("{{diff}}", &self.diff_capped(MAX_DIFF))
    }
}

#[cfg(test)]
mod tests {
    use crate::agents::{glob_match, parse_duration, parse_trigger};

    #[test]
    fn globs() {
        assert!(glob_match("manual/**", "manual/pages/physics.md"));
        assert!(glob_match("src/aylo/plugins/**/*Calls.*", "src/aylo/plugins/physics/PhysicsCalls.cpp"));
        assert!(glob_match("src/aylo/plugins/**/*Forms.luau", "src/aylo/plugins/ui/UiForms.luau"));
        assert!(glob_match("examples/games/**/*.luau", "examples/games/aylo_duel/game/scripts/a.luau"));
        assert!(!glob_match("src/aylo/plugins/**/*Calls.*", "src/aylo/plugins/physics/PhysicsPlugin.cpp"));
        assert!(!glob_match("docs/*.md", "docs/a/b.md"));
        assert!(glob_match("**/*.luau", "a.luau"));
    }

    #[test]
    fn durations() {
        assert_eq!(parse_duration("15m"), Some(900));
        assert_eq!(parse_duration("90s"), Some(90));
        assert_eq!(parse_duration("1h"), Some(3600));
        assert_eq!(parse_duration("0"), Some(0));
        assert_eq!(parse_duration("soon"), None);
    }

    #[test]
    fn default_trigger_parses() {
        let t = parse_trigger(include_str!("../triggers/engine-luau-update.md")).unwrap();
        assert_eq!(t.meta.on, "repo_push");
        assert_eq!(t.meta.assignee, "gamedev");
        assert!(t.prompt.contains("{{diff}}"));
    }
}
