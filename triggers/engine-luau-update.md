---
name: engine-luau-update
description: When the engine's Luau-facing surface changes on main (manual, scripting, engine calls, setup forms), the game adopts it.
enabled: true
on: repo_push
repo: EthanCharpentier667/Aylo-Engine
branch: main
paths:
  - manual/**
  - docs/scripting/**
  - docs/luau/**
  - src/aylo/luau/**
  - src/aylo/scripting/**
  - src/aylo/plugins/**/*Calls.*
  - src/aylo/plugins/**/*Forms.luau
  - examples/games/**/*.luau
debounce: 15m
target_repo: EthanCharpentier667/tempo-strike
assignee: gamedev
helpers: []
title: "[Engine] Adopt engine changes {{range}}"
---

The engine (`{{repo}}`, branch `{{branch}}`) changed its Luau-facing surface between `{{from}}` and `{{to}}`
({{compare_url}}). Bring the game up to date with it.

## Commits
{{commits}}

## Luau-facing files touched
{{files}}

## Diff of those files (may be truncated)
{{diff}}

## What to do
1. Read the commits and the diff above; open the full compare link or the manual pages when you need more context
   (run `engine-update-watch`).
2. Find every place in the game that is affected:
   - **breaking changes** (renamed or removed engine calls, changed component fields or defaults, new required
     declarations, stricter validation): fix them, the game must load and run on the new engine;
   - **new capabilities that replace a workaround** (e.g. a `ctx.call` that became a dedicated setup form or engine
     call, a lifted limitation): migrate the game code to the new way and delete the workaround;
   - purely additive features nobody in the game needs yet: leave them.
3. Update the engine version/commit the game targets if the repository pins one, then build and run the tests.
4. If nothing in the game needs to change, change no file and say so in your summary (one line per commit, why it does
   not affect the game). Maestro then closes this ticket as "not planned".

## Acceptance criteria
- The game builds, loads and passes its tests against engine `{{to}}`.
- No workaround remains for a limitation these commits lifted.
- The summary lists what was migrated, per commit.
