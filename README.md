# Pipeline

**`/pipeline` for [Pi Roam](https://github.com/earendil-works/pi).** Ask for a change. One agent plans it, others build it in git worktrees of their own, and a fresh agent reviews every commit. You get a finished branch. Your own branch stays as it was.

![A chat in Pi that started a pipeline run, and the panel beside it: three agents at work, 4 of 11 tasks done](docs/running.png)

## Install

```sh
git clone https://github.com/forktheseguys/pipeline ~/.config/pi/pipeline
mkdir -p ~/.config/pi/skills
ln -s ~/.config/pi/pipeline/roam/pipeline ~/.config/pi/skills/pipeline
```

Then open a new chat in a project that is a git repository with at least one commit.

You need:

- Pi Roam, with Anthropic, OpenAI Codex or both signed in
- Python 3.9 or later, and Git 2.38 or later. No Python packages.

**Update:** `git -C ~/.config/pi/pipeline pull`

## Use

```text
/pipeline Add a share button to every product page
```

Or in plain words:

- "How is the pipeline doing?"
- "Stop the pipeline."
- "Resume it."

At the end the chat says what works, what doesn't and what nobody checked, and asks before it pushes anything.

![The same chat when the run is done: 11 of 11 tasks accepted, one thing not tried, and the question whether to push the branch](docs/done.png)

## Works well with I need to Pi

A run can take hours, and the chat says little meanwhile. [**I need to Pi**](https://github.com/forktheseguys/i-need-to-pi), our plugins for Pi Roam, show you what is going on. All pictures here have them installed. The skill works without them too.

In Pi, open **Plugins → Add plugin** and paste:

```text
git:github.com/forktheseguys/i-need-to-pi
```

**Pipeline panel.** Right of the chat: who is at work, what is stuck, how far it is, and what isn't merged yet. It finds your runs by itself.

![The panel in four states: running, stuck, blocked, and done but not merged yet](docs/states.png)

**Agent Graph.** Every planner, builder and reviewer the chat started. Click one to see what it did.

![Agent Graph: a chat's /pipeline turn and the four agents it started](docs/agents.png)

**Limits.** A ring for each Claude and Codex plan, at the sidebar's foot. Worth a look before a big run.

## How it works

1. **Plan.** An agent splits your request into tasks. Each has its files, its checks and what "done" means. The chat's agent audits the plan before anything is built.
2. **Build.** Up to three builders at once, each in its own worktree. Tasks that touch the same files wait for each other.
3. **Review.** A fresh agent gets the commit, the criteria and a clean checkout, not the builder's story. It runs the checks again.
4. **Repair.** A rejected task goes back with the findings.
5. **Check the goal.** The last task compares everything together with what you asked for.

Accepted work collects on a branch named `pipeline/<run>`. The planning, building and reviewing is done by models. Who runs when, what counts as accepted and when to stop is decided by a Python program that keeps it all in files, so an interrupted run can be resumed.

## Before you start

- **Workers have a full shell.** Pi's subagents have no edit-only mode. A worktree keeps their work apart, but it is not a sandbox. The skill asks for your OK for a checkout; give it only where you'd let an agent run commands.
- **It uses your plans.** One run can start up to 30 agents. Use it for work worth splitting up, not for a typo.
- **A run moves only while its chat watches it.** Keep Pi open and the computer awake.
- **Merging is yours.** Nothing lands on your branch by itself.

## Settings

[`.bb/pipeline/settings.json`](.bb/pipeline/settings.json):

| Setting | Shipped as |
| --- | --- |
| `model_tiers` | The models to use, best first. One you don't have is skipped |
| `roles` | How hard each role thinks: plan, build, review, summary |
| `limits.parallel` | 3 workers at once |
| `limits.max_spawns` | 30 workers in a run |
| `limits.max_attempts` | 3 tries for a task |
| `limits.run_hours` | 24 hours for a run |

A run keeps the settings it started with. After a blocked run the chat's agent may start a follow-up run, for up to 24 hours from your request. Say so in the request if you want less.

## What's in here

| Folder | |
| --- | --- |
| [`roam/pipeline`](roam/pipeline/SKILL.md) | The skill Pi loads |
| [`.bb/skills`](.bb/skills) | The rules for the chat's agent and for each role |
| [`.bb/pipeline`](.bb/pipeline/README.md) | The program that runs it, its full reference and its tests |

`.bb` is there because the pipeline began in bb, another app for agents, and still runs there. [The reference](.bb/pipeline/README.md) says how. Use a checkout with one of the two, not both.

Run the tests, about 11 minutes, or a quick dry run with made-up agents and real git:

```sh
python3 -m unittest discover -s .bb/pipeline/tests
python3 .bb/pipeline/pipeline.py dry-run
```

## License

[MIT](LICENSE). Not affiliated with Earendil, Anthropic or OpenAI.

The pictures show the real plugins on a test Pi, with a staged run and a scripted model.
