# herdr-cursor-graph

A herdr plugin that draws every agent running in herdr as a graph, with the
subagents each Cursor Agent CLI session spawned branching off to the right.
Other herdr agents appear as cards too; subagent trees are Cursor-only.

Requires herdr 0.9+, `python3` (3.9+, standard library only), and the Cursor
Agent CLI with herdr's Cursor integration (`herdr integration install cursor`).

- Root cards come from `herdr agent list`: working, needs you, ready for review, idle.
- Subagent cards come from Cursor's transcripts in
  `~/.cursor/projects/*/agent-transcripts/<session>/subagents/`, titled by the
  `Task` call that spawned them.
- Enter on a card shows the context it was given (its prompt), its recent tool
  calls, and its latest message.

## Install

```sh
herdr plugin install heyJinansh/herdr-cursor-graph
```

For local development, `herdr plugin link /path/to/herdr-cursor-graph` instead.

Bind a key in `~/.config/herdr/config.toml`, then `herdr server reload-config`:

```toml
[[keys.command]]
key = "prefix+a"
type = "plugin_action"
command = "jinansh.cursor-graph.open"
description = "Cursor agent graph"
```

`python3 cursor_graph.py --snapshot` prints the same tree as text.

## Keys

| Key | Action |
| --- | --- |
| `↑` `↓` / `j` `k` | Move between cards |
| `←` `→` / `h` `l` | Parent / first child |
| `Enter` | Details: prompt, tool calls, latest message |
| `g` | Focus that agent's pane |
| `f` | Toggle active-only (hide finished subagents and idle agents) |
| `q` / `Esc` | Close |

## Limits

Cursor transcripts have no timestamps or tool results, so a subagent's status
is inferred: `done` when its last message has no tool call, `running` while its
transcript was written in the last 20 seconds (or the parent is still working),
otherwise `stopped`. Root status is exact because it comes from herdr.
