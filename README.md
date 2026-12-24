# pr-video

**A Claude Code skill that puts a demo video at the top of your pull request.** Claude writes a short storyboard, and
pr-video runs the real commands, adds your UI recordings, and posts the result to the PR.

![pr-video refusing to film a token, then rendering the redacted version](docs/demo.gif)

That GIF was made by pr-video, from [docs/demo.toml](docs/demo.toml).

## Install

You need [FFmpeg](https://ffmpeg.org/download.html) and Python 3.11 or newer. There are no Python packages to install.
In Claude Code:

```
/plugin marketplace add viik2k/pr-video
/plugin install pr-video@pr-video
```

Then ask for it: *"open a PR for this with a demo video"*.

## What it does

- **Films real commands.** Each terminal scene is run when you render, with its colours, its exit code and how long it
  took. Long pauses are cut, and the video says when they were. If a command fails when it shouldn't, or its output
  doesn't match what you expected, there's no video.
- **Adds recordings and screenshots.** Trim and speed up a clip, or put before and after pictures side by side.
- **Watches for private details.** It won't render a terminal scene, title or caption that shows a token, password,
  private IP, internal hostname, email address or someone else's home folder until you redact it. Your own home folder
  is shortened to `~`. Clips and images aren't scanned, so check those yourself in the `sheet.png` it writes.
- **Posts to the PR.** On GitHub, the files go on an unmerged `pr-media` branch, so they stay out of your main history.
  On Forgejo and Gitea, they're attached to the PR. Posting again replaces the old video.

## Without Claude

```
python skills/pr-video/scripts/prvideo.py render demo.toml
python skills/pr-video/scripts/prvideo.py post .pr-video --pr 42 --dry-run
```

[SKILL.md](skills/pr-video/SKILL.md) covers the storyboard format. GitHub posting uses the
[`gh`](https://cli.github.com) CLI. Forgejo and Gitea need a token in `FORGEJO_TOKEN`.

## Your own banned words

Put regexes in `~/.pr-video-deny`, one per line, to block things only you would know are private, such as server or
customer names. Lines starting with `#` are ignored.

## Limits

- It films commands that run and finish. Record full-screen terminal programs as a clip.
- The privacy check matches patterns, so it can miss things. Look at the video before you post it.
- The videos have no sound.

## Tests

```
python -m unittest discover tests
```

## Licence

[MIT](LICENSE)
