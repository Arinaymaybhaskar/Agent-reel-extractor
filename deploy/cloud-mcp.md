# Private cloud reel reports

The hosted MCP mode queues reel research and returns a private download containing `reel-content.md` and the screenshots that support it. It uses the existing Reel Research media pipeline, then analyses the transcript and exported caption. It requests up to four frames per reel when screen evidence helps explain the content. A job can finish with unavailable entries when individual sources or provider calls fail.

## Free personal deployment

Use an Oracle Cloud **Always Free Ampere A1 Flex** VM in your home region with **2 OCPUs and 12 GB RAM**. Choose an ARM64 Ubuntu image and an Always Free boot volume. Keep the tenancy on the Free Tier and choose resources marked Always Free. Oracle may require a payment card for identity verification, capacity varies by region, and Oracle can reclaim idle compute. Keep local copies of reports you want to retain. You manage the VM and its updates. [Always Free resources](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm) · [Oracle Free Tier FAQ](https://www.oracle.com/cloud/free/faq/)

The free profile runs faster-whisper on the VM and uses Ollama with the `qwen3.5:4b` vision model for reports. It needs no Groq, Grok or OpenAI key. The initial model downloads take disk space and bandwidth, and reports run one reel at a time on CPU. Tailscale Personal provides HTTPS to devices signed into your private Tailscale network. [Ollama model](https://ollama.com/library/qwen3.5:4b) · [Tailscale Personal](https://tailscale.com/pricing) · [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve)

### Set up the VM

1. Install Docker Engine with the Compose plugin and install Tailscale on the VM. Put the project source on the VM. For a manual copy, the build needs `pyproject.toml`, `.dockerignore`, `reelresearch/` and `deploy/`. [Docker on Ubuntu](https://docs.docker.com/engine/install/ubuntu/) · [Tailscale on Linux](https://tailscale.com/docs/install/linux)
2. Join your Tailscale network, then start the private HTTPS proxy. Follow its HTTPS setup prompt if shown. Use the resulting `https://…ts.net` origin in the next step. Keep the MCP port closed in OCI's public network rules.

   ```bash
   sudo tailscale up
   sudo tailscale serve --bg http://127.0.0.1:8787
   ```

3. Generate a random token with `openssl rand -hex 32` and save it in your password manager. From the project directory on the VM, run the following in Bash after replacing the example origin. The prompt accepts the token without echoing it. Run the Docker commands from a shell that can access Docker and passes through these variables.

   ```bash
   export REEL_MCP_PUBLIC_URL=https://reels.example.ts.net
   read -rsp 'MCP token: ' REEL_MCP_TOKEN
   echo
   export REEL_MCP_TOKEN
   export COMPOSE_DISABLE_ENV_FILE=1
   docker compose -f deploy/compose.free.yml up --wait ollama
   docker compose -f deploy/compose.free.yml exec -T ollama ollama pull qwen3.5:4b
   docker compose -f deploy/compose.free.yml up -d --build
   ```

4. From a device on your Tailscale network, check `https://reels.example.ts.net/healthz` with your actual origin. A healthy server returns `{"status":"ok"}`. Submit one authorised reel or MP4 first to check model readiness and report quality. You can check containers with `docker compose -f deploy/compose.free.yml ps` from the same deployment shell.

The Compose profile uses persistent volumes for queued jobs, cached media, transcripts, reports and downloaded models. Run one MCP instance per workspace volume. Report links expire after 15 minutes and can be renewed with `get_report`. Compose reads the settings above from your shell. [Compose environment settings](https://docs.docker.com/compose/how-tos/environment-variables/envvars/#compose_disable_env_file) · [Ollama local-only mode](https://docs.ollama.com/faq#how-do-i-disable-ollamas-cloud-features)

### Optional Grok transcription

The default is local transcription. To opt into xAI on the VM, run these commands in the deployment shell when the worker is idle. If the key is already exported as `XAI_API_KEY`, skip the hidden prompt.

```bash
read -rsp 'xAI API key: ' XAI_API_KEY
echo
export XAI_API_KEY
export REEL_MCP_STT_PROVIDER=xai
docker compose -f deploy/compose.free.yml up -d
```

xAI receives the audio. Ollama still writes the report on the VM. A missing key, failed request, or unusable word timing falls back to faster-whisper. xAI lists REST transcription at $0.10 per audio hour. To return to local-only transcription, unset `REEL_MCP_STT_PROVIDER` and `XAI_API_KEY` and rerun `docker compose up` with the same file. [xAI speech-to-text](https://docs.grok.com/developers/model-capabilities/audio/speech-to-text) · [xAI pricing](https://docs.x.ai/developers/pricing)

## Connect an MCP client

Connect a Streamable HTTP client running on a device in your Tailscale network. Use your actual HTTPS origin with `/mcp` and set its bearer authorization from its secret store. For Codex, use an MCP server entry like this in its configuration.

```toml
[mcp_servers.reelresearch]
url = "https://reels.example.ts.net/mcp"
bearer_token_env_var = "REEL_MCP_TOKEN"
```

Set `REEL_MCP_TOKEN` in the environment that launches Codex using the same token as the service. A web-hosted client needs its own access to your Tailscale network. [Codex MCP configuration](https://developers.openai.com/codex/mcp) · [MCP Streamable HTTP](https://py.sdk.modelcontextprotocol.io/run/)

| MCP tool | Result |
| --- | --- |
| `submit_report` | Takes `urls`, `export_html`, or `upload_ids`, plus an optional `report_language`. Returns a job ID. |
| `get_report` | Takes the job ID. Returns progress or a signed ZIP download once complete. |

Use direct URLs for reels or video posts you are authorised to process. For an Instagram messages export, pass the HTML as `export_html`. The service extracts links and attachment captions and stores only the parsed entries. For a private MP4, send it as a raw `video/mp4` body to `POST /uploads` with the same bearer authorization, then give the returned ID to `submit_report`. Each upload can be up to 128 MiB, each export can be up to 512 KiB, and each job accepts up to 50 distinct sources.

Ask the client to submit the reels, check progress without rapid polling, and return the finished link. Download and extract the ZIP, then open `reel-content.md` alongside its `evidence/` folder when screenshots are included. If cloud IP access to Instagram fails for a source, upload your authorised copy of the clip.

## Test locally

Install the cloud extra into the development environment and run the test suite. The MCP integration test uses a mocked analysis provider.

```powershell
& $Python -m pip install -e '.[cloud]'
& $Python -m unittest discover -s tests -v
```
