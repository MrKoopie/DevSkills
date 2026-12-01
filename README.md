# DevSkills

## Quick install for Codex

Add the public DevSkills marketplace over HTTPS and install the two plugins
used by the development workflow.

```sh
codex plugin marketplace add https://github.com/MrKoopie/DevSkills.git --ref main
codex plugin add development@devskills
codex plugin add git-workflow@devskills
```

If DevSkills is already registered and follows `main`, run
`codex plugin marketplace upgrade devskills` before installing the plugins.
Open your project in a new Codex chat after installation. For desktop setup,
pinned releases, migrations from Feedback Triage and other clients, see the [installation guide](INSTALL.md).

## Plugins

| Plugin | Use it to |
| --- | --- |
| Development | Plan and prototype a feature, build and test it, then run self-review, independent technical review, validation against the original request and user acceptance. |
| Laravel | Design, implement and test Laravel changes, including APIs, Filament and pre-commit checks. |
| UX | Improve layout, spacing, alignment and responsive behavior. |
| Git Workflow | Sync branches, process GitHub PR or GitLab MR feedback, and monitor reviews and CI in Codex. |
| App Modernization | Capture an app's current behavior and use it to verify a staged rewrite. |

## Development quick start

In a new chat for the project you want to change, paste this prompt and replace
the example with your issue link or desired outcome.

> Use `development:feature-workflow` for this feature. Add a shipment report
> that defaults to the previous calendar month and lets authorized users export
> their assigned stores as CSV. Start by mapping the functional requirements.
> Show the requirement IDs, estimates and open questions for me to confirm.

Confirm or correct the requirements, then try the prototype. After you confirm
its behavior, DevSkills prepares the technical plan and asks an independent
reviewer to check it. The workflow reports each build and review separately and
uses a two-row Mermaid diagram to highlight the current step. You can also
invoke any skill below on its own.

| Step | Skill | Suggested next action when ready |
| --- | --- | --- |
| Define and size requirements | [plan-feature](plugins/development/skills/plan-feature/SKILL.md) | Confirm the table or correct a requirement by ID. |
| Walk through the flow and prototype | plan-feature | Try the scenario and confirm the behavior to start technical planning. |
| Review the database and file plan | plan-feature + independent plan reviewer | Build the independently reviewed plan. |
| Implement and test | [build-and-test](plugins/development/skills/build-and-test/SKILL.md) | Check your diff and test evidence against each requirement. |
| Review your own work | [self-review](plugins/development/skills/self-review/SKILL.md) | Hand the tested candidate to an independent reviewer. |
| Review technical quality | [technical-review](plugins/development/skills/technical-review/SKILL.md) | Run functional and UX validation on the reviewed version. |
| Validate functionality and UX | `development:validate-original-request` | Submit the validated candidate for CodeRabbit and human review when authorized. |
| Process both reviews | `git-workflow:process-pr-feedback` | Prepare external acceptance once both reviews cover the candidate and blockers are resolved. |
| Prepare external user acceptance | [user-acceptance](plugins/development/skills/user-acceptance/SKILL.md) | Ask the external tester to run the agreed scenarios on the reviewed version and report their acceptance decision. |

Keep requirements, prototypes, plans and validation versions in the [local feature workspace](plugins/development/references/feature-workspace.md).

When Superpowers executes the plan, each implementer receives the applicable
DevSkills for writing, testing and reviewing their code. A fresh reviewer applies
the technical review skill to the combined change before functional/UX validation.
Developers can test intermediate versions throughout.

Use [refactor](plugins/development/skills/refactor/SKILL.md) independently
or during implementation to restructure code while preserving observed behavior.

## UX

[UX Basics](plugins/ux/skills/ux-basics/SKILL.md) provides practical rules for spacing,
grouping, alignment, readable text, and responsive layouts. The small
[Mailing lists before/after example](plugins/ux/skills/ux-basics/examples/mailing-list-spacing.html)
shows why generous outer padding does not fix cramped internal spacing or detached
actions. Codex and Claude share one source; see the [plugin guide](plugins/ux/README.md).

## Git Workflow

[Merge Origin Main](plugins/git-workflow/skills/merge-origin-main/SKILL.md) brings an
existing branch up to date with `origin/main`, reviews structural and UX effects,
adapts the feature, and validates the combined result against its original goal.
Invoke `merge-origin-main` when reconciling ongoing work with main.

[Pre-push Sync](plugins/git-workflow/skills/pre-push-sync/SKILL.md) fetches the target
branch, checks incoming changes for their impact, integrates them, adapts the work,
and validates before an authorized push. Invoke `pre-push-sync` before pushing.
Pushing, creating a PR, merging into main, and deploying require authorization.

### PR and MR feedback

[Process PR Feedback](plugins/git-workflow/skills/process-pr-feedback/SKILL.md) processes GitHub pull request and GitLab merge request feedback. It retrieves all pages through `gh` or `glab`, checks each distinct claim against the current code, scores valid suggestions, replies in each existing review thread with the pushed fix commit or a reason for not implementing, and then resolves addressed threads where possible.

1. Install or load the plugin from `plugins/git-workflow` in your agent harness.
2. Invoke `git-workflow:process-pr-feedback` with a PR or MR URL, or provide the provider, full repository path, and number.
3. Use `python3 plugins/git-workflow/scripts/fetch_feedback.py github --repo OWNER/REPO --number 123` or `python3 plugins/git-workflow/scripts/fetch_feedback.py gitlab --repo GROUP/PROJECT --number 123` for a read-only feedback inventory. Add `--host HOST` for a self-managed instance.

When several discussions need a decision together, keep one stable number per
discussion and review the evidence, score, and proposed action for each point.
Add `--include-reactions` when collecting feedback for the viewer. It shows
original messages, replies, and emoji reactions. Translations are available
separately.
The [English browser viewer](plugins/git-workflow/skills/process-pr-feedback/assets/review-viewer.html)
automatically loads the [review JSON](plugins/git-workflow/skills/process-pr-feedback/references/review-viewer.md)
from the server. The interface is in English. Findings, recommendations and
other human-readable content follow the user's preferred language. Select and
copy the relevant numbers, then confirm the decision in the existing Codex chat.

Include a short video for every point that changes or references visible GUI
behavior, including small changes. Put the point number, explanation and result
on screen. For authorized remote reviews, use an authenticated,
time-limited HTTPS preview, such as Expose. Serve the HTML, JSON and media with
`Cache-Control: no-store` and verify that sign-out or session expiry blocks
access. Share the URL, sign-in details and expiry privately.

The command paths in this README assume a DevSkills checkout and must be run from its root. If the plugin is installed separately, replace `plugins/git-workflow` in each command with the absolute path to that installed plugin directory.

The value score is 0–100: impact 30, likelihood 20, scope fit 15, durability 15, effort 10, and safety 10. Only independently validated claims receive a score. Scores of 75 or more generally warrant implementation; 50–74 need a tradeoff decision; lower scores are normally deferred. Verified security, data loss, correctness, and contractual issues require explicit consideration regardless of score.

### PR and MR monitoring

[Watch PR Events](plugins/git-workflow/skills/watch-pr-events/SKILL.md) follows an
authorized GitHub PR or GitLab MR in its owning Codex chat. It uses `gh` or `glab`
on the Unix execution host and routes review follow-up to `git-workflow:process-pr-feedback`.
Approval and green CI on the current commit are a milestone. The default watch
continues until merge, unmerged closure, or its original 24-hour deadline.

Run Git Workflow's package and script checks with
`python3 -m unittest discover -s plugins/git-workflow/tests -p 'test_*.py' -v`.
Run the watcher tests from its skill's `scripts` directory with `python3 -m unittest discover`.

## App Modernization

[App Modernization](plugins/app-modernization/README.md) adds `modernize-app` and
`app-behavior-baseline` for staged app rewrites with actual screenshots, Mermaid,
technical/dependency inventories and executable behavior comparisons. Browser and
business scenarios run before rewriting; English code and purpose IDs such as
`F001-ADD-USERS` keep implementation and evidence consistent. It composes available
framework skills and the existing independent original-request validator.

Codex and Claude share the same source. Detailed references load only when needed;
generated evidence stays local and ignored. See the plugin's [usage and validation](plugins/app-modernization/README.md).

## Laravel

[Laravel](plugins/laravel/README.md) provides six skills: architecture (including
safe refactoring), implementation and review, testing, API contracts, Filament,
and pre-commit migration/code-quality checks.
The Codex and Claude marketplace catalogs share one source under `plugins/laravel`.
The plugin contains no agents or delegation requirements. Project discovery is a
short shared checklist, and detailed guidance is loaded only for the task at hand.

See the [skill inventory and usage](plugins/laravel/README.md) and
[validation scenarios](plugins/laravel/tests/scenarios.md). Run its package checks
with `python3 -m unittest discover -s plugins/laravel/tests -p 'test_*.py' -v`.
Catalog registration prepares distribution; it does not install or publish the plugin.

## Original request validation

[Validate Original Request](plugins/development/skills/validate-original-request/SKILL.md) audits an implemented change against its original work item or a user-confirmed conversation brief. Three fresh native subagents separately review functionality and UX, end-to-end business/user processes, and technical quality. The primary validator exercises feature flows and wrong inputs, adds missing negative tests to the project's normal suite, and reconciles all three reviews in one local report under `.ai/triage/`. For visual changes, the report embeds actual browser screenshots of normal, error, and recovery states alongside correlated background I/O. Generated reports and screenshots stay out of Git.

1. Load the `development` plugin in a harness with native subagent support, then invoke `development:validate-original-request` with the target repository, base/head commit SHAs, and issue URL or identifier when available. Supply project run instructions and the available browser environment.
2. For GitHub or GitLab, the parent collects the complete issue and comments with `python3 plugins/development/scripts/fetch_issue.py github --repo OWNER/REPO --number 123` or the corresponding `gitlab` command. Add `--host HOST` for a self-managed instance. Other trackers require an available CLI or connector. If the issue is missing, inaccessible, or incomplete, the parent presents a reconstructed full-conversation brief and waits for your confirmation before launching the subagents.
3. Review the single report's functional, UX, business/process, and technical verdicts, blocking findings, and any new project tests. Before committing validation-related source changes, run `python3 plugins/development/scripts/check_validation_artifacts.py --repo PATH` to reject staged or tracked `.ai/triage/` and `.ai/work/` artifacts.

## Distribution catalogs

All catalogs provide Development and Git Workflow. The Codex and Claude
catalogs also provide Laravel, App Modernization, and UX.

| Harness | Catalog or extension file |
| --- | --- |
| Codex App and CLI | `.agents/plugins/marketplace.json` |
| Claude Code | `.claude-plugin/marketplace.json` |
| Cursor | `.cursor-plugin/marketplace.json` |
| Factory Droid | `.factory-plugin/marketplace.json` |
| GitHub Copilot CLI | `.github/plugin/marketplace.json` |
| Kimi Code | `kimi-marketplace.json` |
| Gemini CLI | `gemini-extension.json` in each supported plugin directory |

Grok Build and Qwen Code can consume the Claude Code marketplace format. Superpowers also documents Antigravity, Devin CLI, OpenCode, Pi, Hermes Agent, and Muse; those use repository installs, packages, or native plugins rather than one of these repository marketplace JSON formats. Their native distribution paths would need separate packaging and validation before claiming support.

These files prepare the local catalogs. They do not publish the plugin to any hosted marketplace or install it in an agent harness.
