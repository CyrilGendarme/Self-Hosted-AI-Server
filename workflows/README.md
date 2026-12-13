Your own ComfyUI workflow templates (mounted at /workflows, JARVIS_WORKFLOWS_DIR).
A file here with the same name as a built-in one (jarvis/workflows) replaces it.
Format and placeholders: jarvis/engines/comfyui.py. List them: GET /api/v1/workflows

For higher-quality images, install the pinned SDXL base checkpoint with
`scripts/download-comfy-models.sh sdxl` (Windows: `scripts/download-comfy-models.ps1 sdxl`)
and choose the `txt2img_sdxl` template in the local UI. It generates at 1024x1024 by default;
the checkpoint uses about 6.5 GB of disk and needs substantially more memory than SD 1.5.
The [model card](https://huggingface.co/stabilityai/stable-diffusion-xl-base-1.0) describes its
OpenRAIL++-M license. After updating the server code, rebuild both services that load workflows:
`docker compose up -d --build api worker-comfy`.
