# Install DevSkills

Install **v0.5.2** from the [published version](https://github.com/MrKoopie/DevSkills/tree/v0.5.2).
You need Git and the client you want to use. Choose the plugins you need.
The full Development workflow uses Git Workflow for PR/MR feedback.
App Modernization uses Development for its independent final audit.
Git Workflow's background PR/MR watch requires Codex on a Unix host.

| Client | Available plugins | Catalog or extension |
| --- | --- | --- |
| Codex App and CLI | Development, UX, Git Workflow, Laravel, App Modernization | [Codex catalog](.agents/plugins/marketplace.json) |
| Claude Code | Development, UX, Git Workflow, Laravel, App Modernization | [Claude catalog](.claude-plugin/marketplace.json) |
| Cursor | Development, Git Workflow | [Cursor catalog](.cursor-plugin/marketplace.json) |
| Factory Droid | Development, Git Workflow | [Factory catalog](.factory-plugin/marketplace.json) |
| GitHub Copilot CLI | Development, Git Workflow | [Copilot catalog](.github/plugin/marketplace.json) |
| Kimi Code | Development, Git Workflow | [Kimi catalog](kimi-marketplace.json) |
| Gemini CLI | Development, Git Workflow | [Development](plugins/development/gemini-extension.json) and [Git Workflow](plugins/git-workflow/gemini-extension.json) |

## Codex App and CLI

Choose one marketplace registration:

- To pin this release, run `codex plugin marketplace add https://github.com/MrKoopie/DevSkills.git --ref v0.5.2`.
- To follow the latest published release on refresh, run
  `codex plugin marketplace add https://github.com/MrKoopie/DevSkills.git --ref main`.

If DevSkills is already registered with a different ref or URL, run
`codex plugin marketplace remove devskills` before registering the new source.
Then install the plugins you need:

```sh
codex plugin add development@devskills
codex plugin add laravel@devskills
codex plugin add app-modernization@devskills
codex plugin add git-workflow@devskills
codex plugin add ux@devskills
codex plugin list --marketplace devskills
```

For the desktop app, restart it, open the Plugins Directory, select DevSkills
and install the desired plugins. Start a new chat to load installed skills.
Run `codex plugin marketplace upgrade devskills` to refresh the registered
source. Refreshing a pinned registration retains its tag. Install any missing
plugins and open a new chat after updating.
See the [Codex plugin documentation](https://developers.openai.com/plugins/build/plugins#add-a-marketplace-from-the-cli).

## Claude Code

Register the tagged marketplace and install the plugins you need:

```sh
claude plugin marketplace add 'MrKoopie/DevSkills#v0.5.2'
claude plugin install development@devskills
claude plugin install laravel@devskills
claude plugin install app-modernization@devskills
claude plugin install git-workflow@devskills
claude plugin install ux@devskills
```

Open `/plugin` in Claude Code to check the installed plugins. Start a new
session, then invoke a skill such as `/laravel:architecture` or
`/git-workflow:process-pr-feedback`.
See the [Claude plugin installation guide](https://code.claude.com/docs/en/plugins/install).

## Checkout for local installation

Factory Droid, Copilot CLI, Kimi Code and Gemini CLI use the released checkout
in the following sections. Clone it once and run their terminal commands
from the resulting DevSkills directory:

```sh
git clone --depth 1 --branch v0.5.2 https://github.com/MrKoopie/DevSkills.git DevSkills
cd DevSkills
git describe --tags --exact-match
```

The last command should print `v0.5.2`. Keep this directory in place
when a client registers it as a local marketplace.

### Update an existing checkout

From your existing DevSkills directory, fetch and switch to the selected release:

```sh
git fetch --depth 1 origin tag v0.5.2 &&
git switch --detach v0.5.2 &&
git describe --tags --exact-match
```

Once the last command prints `v0.5.2`, reinstall or update the plugins
using the instructions for your client below.

## Cursor

1. Open **Customize** and select **From GitHub Repository**.
2. Enter `https://github.com/MrKoopie/DevSkills` and import its plugin marketplace.
3. Install Development and Git Workflow and confirm their skills appear in Customize.

Use the published `main` branch for this import. It contains the latest snapshot;
the CLI examples instead pin the version shown above. See the
[Cursor installation documentation](https://cursor.com/docs/skills#installing-skills-from-a-repository).

## Factory Droid

From the released checkout:

```sh
droid plugin marketplace add .
droid plugin marketplace list
```

Copy the exact registered name shown for this checkout, including capitalization.
Factory derives it from the source, so it may differ from the catalog's
`devskills` name. Enter that registered name when the following command prompts:

```sh
printf 'Registered marketplace name: '
read -r marketplace_name
droid plugin install "development@$marketplace_name"
droid plugin install "git-workflow@$marketplace_name"
droid plugin list
```

Start a new Droid session to load the plugin. See the
[Factory plugin documentation](https://docs.factory.com/harness/plugins).

## GitHub Copilot CLI

From the released checkout:

```sh
copilot plugin marketplace add .
copilot plugin install development@devskills
copilot plugin install git-workflow@devskills
copilot plugin list
```

Start a new Copilot session and check the installed plugin. See the
[Copilot plugin installation guide](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/plugins-finding-installing).

## Kimi Code

Start `kimi` from the released checkout. In its TUI, run:

```text
/plugins install ./plugins/development
/plugins install ./plugins/git-workflow
/plugins list
/reload
```

You can also browse the packaged catalog with
`/plugins marketplace ./kimi-marketplace.json`. Kimi copies a local plugin
into its managed directory; reinstall it to pick up a different version.
See the [Kimi plugin documentation](https://moonshotai.github.io/kimi-code/en/customization/plugins.html).

## Gemini CLI

From the released checkout, install each extension from its own directory:

```sh
gemini extensions install ./plugins/development
gemini extensions install ./plugins/git-workflow
gemini extensions list
```

If an extension is already installed from this checkout, switch the checkout
to the newer release as described above, then update the installed copy:

```sh
gemini extensions update development
gemini extensions update git-workflow
gemini extensions list
```

If you are switching source directories or selecting an older release, uninstall
each affected extension by name with `gemini extensions uninstall <name>`,
then run its install command from the selected checkout. Start a new Gemini
session to load the updated skills and agents.
See the [Gemini extension reference](https://geminicli.com/docs/extensions/reference/).

## Upgrade from Feedback Triage

The replacement skills are available from v0.5.0. In Codex, if the marketplace
follows `main`, run `codex plugin marketplace upgrade devskills`. If it is
pinned to an older release, use the registration steps above to remove the
existing marketplace and register a tag at v0.5.0 or later, or switch to
`main`. For checkout-based clients, [update the existing checkout](#update-an-existing-checkout)
to the selected release. For Cursor, refresh the marketplace that follows
public `main`.

Install or update Development and Git Workflow. Use
`development:validate-original-request` for original-request validation,
`git-workflow:process-pr-feedback` for PR/MR feedback, and
`git-workflow:watch-pr-events` for monitoring in Codex.

If your client still lists the old Feedback Triage plugin, remove it through the
client's plugin manager after confirming the replacement plugins are available.
In Codex, run `codex plugin remove feedback-triage@devskills`, then open a new chat.

## Change versions and troubleshoot

1. For another release, use that version's installation guide, register its tag
   or checkout, and reinstall or update the plugins in your client's manager.
2. If a plugin command is unavailable, check your client's version and its
   linked installation documentation. The catalogs above show which plugins
   each client can discover.
3. If installation succeeds but skills are missing, check the client's
   installed-plugin list and start a fresh session. Use `/reload` in Kimi.
