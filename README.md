# AI Video Automation Tool

A local Python studio for turning a concept into an original, narrated stick-figure video. Write or import a storyboard, approve Higgsfield generation in batches, review the assets, and render a YouTube-ready package with FFmpeg.

| Production mode | Visual treatment |
| --- | --- |
| Illustrated | Higgsfield illustrations with local pans, pushes, pullbacks, rises, and locked shots |
| Hybrid | Local camera movement plus Higgsfield image-to-video for selected scenes |
| Fully Animated | Every scene uses a Higgsfield image-to-video clip |

All modes support **16:9 landscape** and **9:16 vertical** exports at 720p or 1080p. Every illustrated shot uses the same generated character reference. Actual narration length drives the timeline, regardless of the target length entered during planning.

## Install

Clone this repository, then run these commands from its root. The recommended setup uses [uv](https://docs.astral.sh/uv/getting-started/installation/) and [Node.js with npm](https://nodejs.org/en/download). uv can download Python 3.12 and installs locked dependencies into a local virtual environment. FFmpeg comes from the platform-specific `imageio-ffmpeg` wheel when a system binary is unavailable.

```sh
git clone https://github.com/kiriko00/ai-video-automation-tool.git
cd ai-video-automation-tool
uv sync --locked --python 3.12 --no-dev
uv run --locked --no-dev python -m video_tool.setup_tools --with-codex
```

The installer downloads the official Higgsfield and Codex CLIs to the ignored `.tools/` directory and checks their versions and FFmpeg. Omit `--with-codex` if you plan to import storyboard JSON. You can also [install Higgsfield](https://github.com/higgsfield-ai/cli#installation) and [install Codex](https://learn.chatgpt.com/docs/codex/cli) independently and put them on your PATH. Python 3.11 or later is supported. To use a particular FFmpeg build, set `IMAGEIO_FFMPEG_EXE` to its executable path. Rendering uses FFmpeg's libx264 encoder and optional burnt captions require a build with libass.

## Authenticate

### Higgsfield

Use your own Higgsfield account and select the workspace whose credits will pay for generation. The official CLI opens a browser for sign-in and manages its session locally. [Higgsfield CLI](https://higgsfield.ai/cli) · [CLI setup and billing guide](https://higgsfield.ai/blog/higgsfield-cli)

If you installed the tools into `.tools/`, add their shims to the current terminal session. With a global installation, use your existing PATH.

```sh
# macOS / Linux
export PATH="$PWD/.tools/node_modules/.bin:$PATH"
```

```powershell
# Windows PowerShell
$env:Path = "$PWD\.tools\node_modules\.bin;$env:Path"
```

```sh
higgsfield auth login
higgsfield workspace list
higgsfield workspace set <workspace_id>
higgsfield account status
higgsfield voices list
```

Copy a returned voice ID and its type into the app's Setup page, then select a compatible speech engine. **Setup → Connections and voice catalog** lists voices and checks the installed tools and accounts. The app uses the selected CLI workspace and standard generation credits. Web-only unlimited-generation offers do not cover these jobs. [Higgsfield integration billing](https://higgsfield.ai/creator-hub/help-center/integrations/what-is-higgsfield-mcp)

### Codex planning

Run `codex login` and `codex login status` if you want concept-to-storyboard generation. Codex access and usage are separate from Higgsfield. Use a ChatGPT account with Codex access, or use an OpenAI API key through the official Codex sign-in flow for usage-based billing. Paste or upload a manual storyboard to work without Codex. [Codex authentication](https://learn.chatgpt.com/docs/auth?surface=cli)

The app resolves repository-installed tools first, then checks PATH. `HIGGSFIELD_BIN` and `CODEX_BIN` can point to explicit executables. If a global Windows install only exposes a `.cmd` shim, use the automated local installation or point the relevant variable to the native `.exe`.

## Make a video

```sh
uv run --locked --no-dev streamlit run app.py
```

Streamlit listens on `http://127.0.0.1:8501` by default. The studio is meant for local, single-operator use.

1. **Setup.** Create a project with your premise, target duration of 15–300 seconds, aspect ratio, and production mode. Choose an art direction or write your own. Add your Higgsfield voice, edit options, and an optional music file you have permission to publish.
2. **Storyboard.** Ask Codex to write a plan or import a JSON storyboard. Review the hook, spoken lines, visual metaphors, camera directions, and animation prompts. Edit, reorder, duplicate, or remove individual scenes. [Example storyboard JSON](examples/storyboard.json)
3. **Character reference.** In Production, get a quote and explicitly approve the reference generation. Review the model sheet before quoting illustrations. Regenerate it if the character needs revision.
4. **Illustrations and narration.** Quote and approve the stages separately. You can generate either stage after configuring its inputs. Illustrations reuse the character reference job ID, and narration uses the selected voice consistently across scenes.
5. **Animation.** Quote the scenes marked for animation after their illustrations and narration are ready. The app uses the illustration as the start frame and chooses the clip length from the narration duration and model limits.
6. **Review.** Preview the reference, image, voice, or animation. Render an individual narration-synced scene preview locally. To revise a scene, edit its prompts in Storyboard or enable regeneration in Production and select only the assets you want to replace.
7. **Export.** Render and download the YouTube package. It contains `video.mp4` (H.264/AAC with a selectable subtitle track), `subtitles.srt`, `script.md`, `storyboard.json`, a 1280×720 `thumbnail.jpg`, `title.txt`, and `description.txt`. Upload the finished material to YouTube using your own account.

### Costs and recovery

- **Credit approval.** Each batch shows its model, selected assets, and provider-supplied estimates before submission. Estimates expire after 10 minutes. Unpriced jobs require an additional explicit approval. Estimates do not cap the provider's final charges.
- **Persistent jobs.** The app records each intent before submitting and saves the returned job ID before polling. It can resume a remotely running job or retry a failed download from its existing ID. Use **Refresh saved jobs** after reopening a project.
- **Uncertain submissions.** If a request may have reached Higgsfield before connectivity was lost, the app blocks repeat submission for that asset. Check Higgsfield's generation history. In **Generation log and recovery**, enter the matching job ID, or clear the attempt after verifying no matching job exists. Clearing a job enables a new quote and approval.
- **Selective replacement.** Changing narration invalidates its voice clip, and changing a visual prompt invalidates that scene's illustration and dependent animation. Changing the character reference invalidates its dependent illustrations. Unchanged assets remain available. Previous attempts are kept in project history.
- **Project files.** Project JSON and media live in `projects/<id>/`. Set `AI_VIDEO_PROJECTS` to change the root directory. Back up the complete project folder to preserve exports, assets, and generation history. Project files contain creative material and job IDs. CLI credentials remain in the CLIs' own stores.

## Architecture and provider interfaces

| Component | Role |
| --- | --- |
| `app.py`, `video_tool/studio.py` | Streamlit workspace, review controls, background tasks, cost approval, and export downloads |
| `video_tool/models.py`, `video_tool/storage.py` | Schema validation, stable scene IDs, atomic JSON writes, and project locking |
| `video_tool/providers.py`, `video_tool/pipeline.py` | Official CLI adapters, request fingerprints, quotes, persistent job states, and media retrieval |
| `video_tool/media.py`, `video_tool/render.py` | Asset validation, FFmpeg editing and audio mix, captions, thumbnail, and ZIP package |

The application invokes the official Higgsfield CLI with argument lists. It uses `generate cost`, asynchronous `generate create --json`, and `generate get <job_id> --json`. The provider guide documents job IDs and result URLs, and the model catalog documents the parameters used here. [CLI source and commands](https://github.com/higgsfield-ai/cli) · [Model catalog](https://github.com/higgsfield-ai/cli/blob/main/MODELS.md) · [Generation and cost guide](https://higgsfield.ai/blog/higgsfield-cli)

| Stage | Documented model ID and inputs |
| --- | --- |
| Reference and illustration | `nano_banana_2` or `nano_banana_flash`. Scenes pass the approved reference through `--image`. |
| Animation | `kling3_0` in Pro mode or `veo3_1` with the Fast variant. Both take `--start-image`. |
| Voiceover | `text2speech_v2` with a documented variant and a voice ID/type from `voices list`. |

Higgsfield's official MCP connector also uses authenticated plan credits and exposes media tools. This app integrates through the CLI, so a separate MCP connection is unnecessary. The CLI catalog lists an `llm_text` utility and refers to authenticated schema discovery. The public catalog does not establish a structured storyboard output contract for it. Planning uses `codex exec --output-schema` with an isolated working directory and a locally validated response, or the same schema through manual JSON import. [Higgsfield MCP](https://higgsfield.ai/mcp) · [CLI model catalog](https://github.com/higgsfield-ai/cli/blob/main/MODELS.md) · [Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)

## Tests

```sh
uv sync --locked --python 3.12
uv run --locked ruff check .
uv run --locked pytest -q
```

GitHub Actions installs locked dependencies and runs the suite on Linux, macOS, and Windows. Tests mock provider commands and responses, isolate project files, and cover credit approval, changed plans and workspaces, job-ID recovery, missing assets, selective regeneration, storyboard import, and the Streamlit workflow. The render smoke tests use real FFmpeg and fixture-only images, audio, and clips to verify landscape Illustrated and portrait Hybrid exports, mime-compatible video, audio and subtitle tracks, burnt captions, the music mix, scene previews, and the ZIP package. The suite uses no accounts and sends no paid generation requests. Production requires real provider results.

## Limitations

- Live authenticated Higgsfield and Codex generation was not exercised during development. Provider models, pricing, available voices, and workspace access can change. Use the CLI version and account checks in Setup when troubleshooting.
- The planning duration is a target. Recorded speech and short pauses set the rendered length. Kling 3.0 supports clips up to 15 seconds and Veo 3.1 supports 4, 6, or 8 seconds. The editor trims, retimes, or holds the final frame to fit. Split unusually long scenes before animating them. [Kling 3.0](https://higgsfield.ai/kling/3) · [Model catalog](https://github.com/higgsfield-ai/cli/blob/main/MODELS.md)
- Subtitle cues are phrase-level estimates within each measured narration clip. They have no word-level forced alignment. Generative models can still drift from the original character design, so review each scene before publication.
- Generation uses one selected Higgsfield workspace per project and a single active task per project. Large renders and provider results consume local disk space. Finished exports and previous assets remain on disk for recovery.
- The app assembles files for publication. YouTube account access and uploading are outside the app.

## License

[MIT](LICENSE). Higgsfield, Codex, and media rights remain subject to their respective terms.
