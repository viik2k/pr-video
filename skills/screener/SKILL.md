---
name: screener
description: Make a short demo video of a pull request's change actually working, and put it at the top of the PR. Use when opening or updating a PR that needs a demo, video, GIF or screen recording, or when the user asks to show, record or demo a change. Runs real commands and stitches in UI recordings and screenshots. Needs FFmpeg and Python 3.11+.
---

# Screener

You write a storyboard. `scripts/screener.py` runs it for real and writes `demo.mp4`, `demo.gif` and `sheet.png`.

## Steps

1. **Pick what proves the change.** Show it working, not the diff. A good order is the old behaviour, the new
   behaviour, then a check that passes. Two to five scenes, under 90 seconds.
2. **Write the storyboard** (below) outside the repo, or somewhere that won't be committed. For the old behaviour, use
   a second checkout: `git worktree add ../base main`, then `cwd = "../base"` on that scene.
3. **Render:** `python3 <skill-dir>/scripts/screener.py render demo.toml` (on Windows, `python`)
4. **Look at `sheet.png`.** It shows the middle and end of every scene. Check that the text is readable, each caption
   matches its picture, and nothing private is showing. Clips and images are only checked by you.
5. **Post it**, once the user has asked for the PR to be opened or updated:
   `python3 <skill-dir>/scripts/screener.py post .screener --pr 42` (`--dry-run` shows the result first).
6. **When the PR changes, render and post again.** The old video in the PR body is replaced.

## Storyboard

```toml
title = "Retry failed uploads"
subtitle = "acme/uploader #42"
setup = ["npm run build"]            # run first, not shown; each must finish and exit 0
redact = ['cust_\w+']                # regexes to black out in terminal scenes

[[scene]]
caption = "Before: one dropped connection loses the upload"
run = "node upload.js big.zip --flaky"
cwd = "../base"
exit = 1                             # this one is meant to fail

[[scene]]
caption = "After: it retries and finishes"
clip = "after.webm"
start = 2
end = 14
speed = 2                            # the video says so on screen

[[scene]]
caption = "The new tests pass"
run = "npm test"
expect = "0 failed"                  # regex the output must match
```

Every scene takes a `caption` (up to 140 characters) and exactly one of these. Paths are relative to the storyboard.

| Scene | Other keys |
|---|---|
| `run = "command"` | `cwd`, `exit` (default 0), `expect`, `timeout` (120), `seconds` (most time spent on output, 20), `hold` (pause at the end), `shell` |
| `clip = "file"` | `start`, `end` (seconds into the clip), `speed` |
| `image = "file"` | `seconds` (4) |
| `before = "file"`, `after = "file"` | `seconds` (4). Two images side by side, labelled |

For the whole video: `title`, `subtitle`, `setup`, `cwd`, `shell`, `redact`, `allow`, `font`, `max_seconds` (90),
`max_mb` (10 per file).

- `run` uses `sh`, or `cmd` on Windows. To change that, give a list: `shell = ["bash", "-c"]`.
- Commands have no terminal attached and can't be typed into. Record full-screen terminal programs as a clip.
- A command must finish. Start servers yourself before rendering, and stop them after.

## Rules

- **Never fake it.** Don't echo made-up output, write a script that pretends to be the program, or edit a recording to
  hide a failure. If a scene fails, fix the change or tell the user.
- **End on a check:** a `run` scene with `expect`, such as the tests or a request to the running service.
- **Don't wave the privacy guard through.** `render` refuses to show tokens, passwords, private IPs, internal hostnames,
  email addresses and other people's home folders. Yours is shortened to `~`. Redact what it finds. Use `allow` only for
  things that are safe for everyone who can see the PR. Tokens and passwords can't be allowed.
- **On a public repo the video is public,** and stays in the branch history even after the PR changes.
- If there is nothing to show, say so in the PR instead of making an empty video.

## Recording a UI

Playwright records without a visible browser. Use the one the project already has:

```js
const context = await browser.newContext({
  viewport: { width: 1280, height: 640 },               // fills the frame exactly
  recordVideo: { dir: "clips", size: { width: 1280, height: 640 } },
});
const page = await context.newPage();
// drive the change, with page.waitForTimeout(800) between steps so people can follow
await context.close();                                  // the video is written here
```

For before and after pictures, `page.screenshot()` at the same size works well. For a desktop app, record with FFmpeg
(`-f gdigrab` on Windows, `-f avfoundation` on macOS, `-f x11grab` on Linux), and only that app's window.

## Where the video goes

- **GitHub:** `post` pushes the files to a `pr-media` branch that shares no history with your code and is never merged,
  then edits the PR with `gh`. Your checkout isn't touched. `--remote` picks the repo to push to and `--branch` renames
  the branch.
- **Forgejo and Gitea:** `post` attaches the files to the PR. Set `FORGEJO_TOKEN`, and `--url` if the web address differs
  from the git host.
- **Anywhere else:** upload `demo.gif` and `demo.mp4` by hand.
