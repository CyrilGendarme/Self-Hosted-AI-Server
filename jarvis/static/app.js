(() => {
  const apiKeyInput = document.querySelector("#api-key");
  const connection = document.querySelector("#connection-status");
  const statusGrid = document.querySelector("#engine-status");
  const savedKey = sessionStorage.getItem("jarvis-api-key") || "";
  apiKeyInput.value = savedKey;
  let profiles = [];
  let workflows = {};
  let voices = [];
  let voiceDetails = [];
  const pendingPolls = new Set();

  async function api(path, options = {}) {
    const headers = new Headers(options.headers || {});
    if (apiKeyInput.value.trim()) headers.set("X-API-Key", apiKeyInput.value.trim());
    if (options.body && !(options.body instanceof FormData)) headers.set("Content-Type", "application/json");
    const response = await fetch(path, { ...options, headers });
    if (!response.ok) {
      let detail = `${response.status} ${response.statusText}`;
      try {
        const body = await response.json();
        detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail || body);
      } catch {
        const text = await response.text();
        if (text) detail = text;
      }
      throw new Error(detail);
    }
    if (response.status === 204) return null;
    const type = response.headers.get("content-type") || "";
    return type.includes("application/json") ? response.json() : response;
  }

  function showMessage(target, text, isError = false) {
    target.replaceChildren();
    const message = document.createElement("p");
    message.className = isError ? "notice error" : "notice";
    message.textContent = text;
    target.append(message);
  }

  function addOption(select, value, label) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = label;
    select.append(option);
  }

  function fillSelect(select, items, placeholder) {
    select.replaceChildren();
    addOption(select, "", placeholder);
    for (const [value, label] of items) addOption(select, value, label);
  }

  function selectedProfile(form) {
    const value = new FormData(form).get("profile");
    return value || undefined;
  }

  function fieldsToJson(form, names) {
    const data = new FormData(form);
    const body = {};
    for (const name of names) {
      const value = data.get(name);
      if (value !== null && String(value).trim() !== "") {
        body[name] = ["width", "height", "steps", "cfg", "frames", "fps", "denoise", "seed", "duration", "bpm", "seconds", "music_db"].includes(name)
          ? Number(value)
          : ["audio_codes", "music"].includes(name) ? value === "true" : value;
      }
    }
    return body;
  }

  function addAction(parent, label, action) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary";
    button.textContent = label;
    button.addEventListener("click", action);
    parent.append(button);
  }

  async function appendFile(parent, file) {
    const fileUrl = new URL(file.url, location.href);
    const response = await api(fileUrl.pathname + fileUrl.search);
    const blob = await response.blob();
    const objectUrl = URL.createObjectURL(blob);
    const contentType = file.content_type || blob.type;
    if (contentType.startsWith("image/")) {
      const image = document.createElement("img");
      image.src = objectUrl;
      image.alt = file.filename || "Generated image";
      parent.append(image);
    } else if (contentType.startsWith("audio/")) {
      const audio = document.createElement("audio");
      audio.controls = true;
      audio.src = objectUrl;
      parent.append(audio);
    } else if (contentType.startsWith("video/")) {
      const video = document.createElement("video");
      video.controls = true;
      video.playsInline = true;
      video.src = objectUrl;
      parent.append(video);
    } else if (contentType.startsWith("text/") || ["application/json", "application/x-subrip"].includes(contentType)) {
      const preview = document.createElement("pre");
      preview.textContent = await blob.text();
      parent.append(preview);
    }
    const link = document.createElement("a");
    link.href = objectUrl;
    link.download = file.filename || file.key?.split("/").pop() || "output";
    link.textContent = `Download ${link.download}`;
    parent.append(link);
  }

  async function renderResult(target, value, label = "Result") {
    const card = document.createElement("article");
    card.className = "output-card";
    const title = document.createElement("strong");
    title.textContent = label;
    card.append(title);
    const details = document.createElement("pre");
    details.textContent = JSON.stringify(value, null, 2);
    card.append(details);
    const id = value?.id || value?.job_id;
    if (id) {
      const actions = document.createElement("div");
      actions.className = "actions";
      addAction(actions, "Open job", () => {
        document.querySelector('[data-panel="jobs-panel"]').click();
        refreshJobs().catch((error) => showMessage(document.querySelector("#job-list"), error.message, true));
      });
      if (value.feedback_url || value.feedback_url === "") {
        addAction(actions, "Mark OK", () => sendFeedback(id, true, card));
        addAction(actions, "Mark not OK", () => sendFeedback(id, false, card));
      }
      card.append(actions);
    }
    target.replaceChildren(card);
    const result = value?.result || value;
    if (Array.isArray(result?.files)) {
      for (const file of result.files) {
        try {
          await appendFile(card, file);
        } catch (error) {
          const warning = document.createElement("p");
          warning.className = "error-text";
          warning.textContent = `Could not load ${file.filename || "output"}: ${error.message}`;
          card.append(warning);
        }
      }
    }
    if (typeof value?.content === "string") {
      const content = document.createElement("pre");
      content.textContent = value.content;
      card.prepend(content);
    } else if (typeof result?.text === "string") {
      const content = document.createElement("pre");
      content.textContent = result.text;
      card.prepend(content);
    }
  }

  async function sendFeedback(jobId, ok, target) {
    try {
      const result = await api(`/api/v1/feedback/${encodeURIComponent(jobId)}`, {
        method: "POST",
        body: JSON.stringify({ ok }),
      });
      const message = document.createElement("p");
      message.className = "notice success";
      message.textContent = `Feedback saved: ${result.ok ? "OK" : "not OK"}.`;
      target.append(message);
    } catch (error) {
      const message = document.createElement("p");
      message.className = "notice error";
      message.textContent = error.message;
      target.append(message);
    }
  }

  function populateProfiles() {
    document.querySelectorAll(".profile-select").forEach((select) => {
      const engine = select.dataset.engine;
      const options = profiles.filter((profile) => profile.engine === engine)
        .map((profile) => [profile.id, `${profile.name}${profile.model ? ` · ${profile.model}` : ""}`]);
      fillSelect(select, options, "No profile");
    });
  }

  function populateWorkflows() {
    document.querySelectorAll(".workflow-select").forEach((select) => {
      const options = Object.entries(workflows)
        .filter(([, workflow]) => !workflow.kind || workflow.kind === formKind(select.form))
        .map(([name]) => [name, name === "animatediff_txt2vid_1080p" ? "AnimateDiff · 1080p (upscaled)" : name]);
      fillSelect(select, options, "Server default");
      select.onchange = () => updateWorkflowPlaceholders(select);
      updateWorkflowPlaceholders(select);
    });
  }

  function formKind(form) {
    return { "video-form": "video_generate", "music-form": "music_generate" }[form.id] || "image_generate";
  }

  function updateWorkflowPlaceholders(select) {
    const defaultName = { video_generate: "animatediff_txt2vid", music_generate: "ace15_music" }[formKind(select.form)] || "txt2img_sd15";
    const workflow = workflows[select.value || defaultName] || {};
    const defaults = workflow.defaults || {};
    const hint = select.form.querySelector(".workflow-hint");
    if (hint) hint.textContent = workflow.description || "";
    for (const [name, fallback] of Object.entries({ width: "512", height: "512", steps: "20", cfg: "7", frames: "8", fps: "8", duration: "60", bpm: "90", key: "C major" })) {
      const input = select.form.elements.namedItem(name);
      if (input) input.placeholder = String(defaults[name] ?? fallback);
    }
  }

  async function refreshProfiles() {
    const data = await api("/api/v1/profiles");
    profiles = data.items;
    populateProfiles();
    const list = document.querySelector("#profile-list");
    list.replaceChildren();
    if (!profiles.length) {
      list.textContent = "No profiles available for this API key.";
      list.className = "list empty";
      return;
    }
    list.className = "list";
    for (const profile of profiles) {
      const item = document.createElement("article");
      item.className = "list-item";
      const text = document.createElement("div");
      text.className = "metadata";
      const name = document.createElement("strong");
      name.textContent = profile.name;
      const metadata = document.createElement("small");
      metadata.textContent = `${profile.engine} · ${profile.model || "default model"}${profile.training ? " · training" : ""}`;
      text.append(name, metadata);
      item.append(text);
      const badge = document.createElement("span");
      badge.className = "pill";
      badge.textContent = profile.shared ? "shared" : "private";
      item.append(badge);
      if (REFERENCE_KINDS[profile.engine]) item.append(referenceEditor(profile));
      list.append(item);
    }
  }

  // What each kind of profile keeps (POST /api/v1/profiles/{id}/references)
  const REFERENCE_KINDS = {
    image: { accept: "image/png,image/jpeg,image/webp", what: "Reference images (characters, objects, style), up to 4" },
    video: { accept: "image/png,image/jpeg,image/webp", what: "Character image, animated as the first frame (Wan 2.2)" },
    music: { accept: "audio/mpeg,audio/wav,audio/flac,audio/ogg", what: "Reference track: the music takes its sound" },
    tts: { accept: "audio/wav", what: "Character voices (WAV, 3 to 30 s, one person), up to 8; the first is the profile's voice" },
  };

  function referenceEditor(profile) {
    const kind = REFERENCE_KINDS[profile.engine];
    const box = document.createElement("details");
    box.className = "wide";
    const summary = document.createElement("summary");
    summary.textContent = `References (${profile.references.length})`;
    const hint = document.createElement("small");
    hint.textContent = kind.what;
    box.append(summary, hint);
    for (const ref of profile.references) {
      const row = document.createElement("div");
      row.className = "inline-fields";
      const label = document.createElement("span");
      label.textContent = `${profile.engine === "tts" ? "clone:" : ""}${ref.name}${ref.language ? ` (${ref.language})` : ""}`;
      row.append(label);
      addAction(row, "Open", async () => {
        const response = await fetch(ref.url, { headers: { "X-API-Key": apiKeyInput.value.trim() } });
        window.open(URL.createObjectURL(await response.blob()), "_blank");
      });
      addAction(row, "Delete", async () => {
        await api(`/api/v1/profiles/${profile.id}/references/${encodeURIComponent(ref.name)}`, { method: "DELETE" });
        await refreshProfiles();
      });
      box.append(row);
    }
    const form = document.createElement("form");
    form.className = "inline-fields";
    form.innerHTML = `<label>Name<input name="name" required pattern="[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"></label>
      <label>File<input name="file" type="file" required accept="${kind.accept}"></label>` +
      (profile.engine === "tts" ? `<label>Language<input name="language" required placeholder="fr"></label>
      <label class="check"><input name="consent" type="checkbox" value="true" required> I have the speaker's permission</label>` : "") +
      `<button type="submit">Add reference</button>`;
    const message = document.createElement("small");
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      try {
        await api(`/api/v1/profiles/${profile.id}/references`, { method: "POST", body: new FormData(form) });
        await refreshProfiles();
      } catch (error) {
        message.textContent = error.message;
      }
    });
    box.append(form, message);
    return box;
  }

  async function refreshJobs() {
    const data = await api("/api/v1/jobs?limit=30");
    const list = document.querySelector("#job-list");
    list.replaceChildren();
    if (!data.items.length) {
      list.textContent = "No jobs yet. Start a test from another tab.";
      list.className = "list empty";
      return;
    }
    list.className = "list";
    for (const job of data.items) {
      const item = document.createElement("article");
      item.className = "list-item";
      const text = document.createElement("div");
      text.className = "metadata";
      const title = document.createElement("strong");
      title.textContent = `${job.kind} · ${job.status}`;
      const info = document.createElement("small");
      info.textContent = `${job.id} · ${new Date(job.created_at).toLocaleString()}${job.profile ? ` · ${job.profile}` : ""}`;
      text.append(title, info);
      item.append(text);
      const actions = document.createElement("div");
      actions.className = "actions";
      addAction(actions, "View result", () => renderResult(item, job, "Job details"));
      if (["queued", "running"].includes(job.status)) {
        addAction(actions, "Cancel", async () => {
          try {
            await api(`/api/v1/jobs/${encodeURIComponent(job.id)}`, { method: "DELETE" });
            await refreshJobs();
          } catch (error) {
            showMessage(list, error.message, true);
          }
        });
        if (!pendingPolls.has(job.id)) pollJob(job.id);
      }
      if (job.feedback_url && job.status === "succeeded") {
        addAction(actions, "OK", () => sendFeedback(job.id, true, item));
        addAction(actions, "Not OK", () => sendFeedback(job.id, false, item));
      }
      item.append(actions);
      if (job.error) {
        const error = document.createElement("small");
        error.className = "error-text";
        error.textContent = job.error;
        item.append(error);
      }
      list.append(item);
    }
  }

  async function pollJob(jobId, resultTarget = null, resultLabel = "Job result") {
    pendingPolls.add(jobId);
    try {
      let job;
      while (true) {
        await new Promise((resolve) => setTimeout(resolve, 1800));
        job = await api(`/api/v1/jobs/${encodeURIComponent(jobId)}`);
        if (!["queued", "running"].includes(job.status)) break;
      }
      if (resultTarget) await renderResult(resultTarget, job, resultLabel);
      await refreshJobs();
    } catch (error) {
      showMessage(document.querySelector("#job-list"), error.message, true);
    } finally {
      pendingPolls.delete(jobId);
    }
  }

  // The fleet as cards: one per AI server (admin keys), or what the fleet offers (other keys)
  function fleetEntries(fleet, engines) {
    const entries = [];
    if (fleet.nodes) {
      for (const node of fleet.nodes) {
        const caps = node.capabilities || {};
        const lines = [node.version_ok === false
          ? `Online · version ${node.version || "?"} ≠ hub ${fleet.hub_version || "?"} (not used)`
          : `Online · ${node.mode || ""}${node.tunnel === false ? " · tunnel down" : ""}`];
        if (caps.llm?.length) lines.push(`Chat: ${caps.llm.join(", ")}`);
        if (caps.comfy?.length) lines.push(`Images/video/music: ${caps.comfy.join(", ")}`);
        const speech = ["tts", "stt"].filter((c) => caps[c] && (caps[c] === true || caps[c].length !== 0));
        if (speech.length) lines.push(`Speech: ${speech.map((c) => c === "tts" ? "text to speech" : "speech to text").join(", ")}`);
        const units = Object.entries(node.units || {});
        const busy = units.reduce((n, [, u]) => n + (u.busy || 0), 0);
        const max = units.reduce((n, [, u]) => n + (u.max || 0), 0);
        const pending = units.reduce((n, [, u]) => n + (u.pending || 0), 0);
        lines.push(`Jobs: ${busy}/${max} running${pending ? ` · ${pending} waiting` : ""}`);
        entries.push([`Server ${node.name}`, lines.join("\n")]);
      }
      if (!fleet.nodes.length) entries.push(["AI servers", "None online: jobs wait until a server joins"]);
    } else {
      const offered = Object.entries(fleet.queues || {}).filter(([, q]) => q.available).map(([q]) => q);
      entries.push(["Fleet offers", offered.join(", ") || "nothing online"]);
    }
    entries.push(["Storage", engines.storage || "Unknown"]);
    return entries;
  }

  async function refreshStatus() {
    try {
      const health = await api("/health");
      connection.className = "notice success";
      connection.textContent = `${health.service} ${health.version} is online.`;
      if (!apiKeyInput.value.trim()) {
        statusGrid.replaceChildren();
        return;
      }
      const [data, fleet] = await Promise.all([api("/api/v1/engines"), api("/api/v1/fleet").catch(() => null)]);
      statusGrid.replaceChildren();
      // Fleet mode: the AI servers subscribed to this hub and what each offers; the engines of the
      // hub machine itself matter only when it runs AI work too
      const entries = fleet?.fleet ? fleetEntries(fleet, data) : [
        ["Ollama", data.ollama?.online ? "Online" : "Offline"],
        ["ComfyUI", data.comfyui?.online ? "Online" : "Offline"],
        ["Workers", `${data.workers?.count || 0} connected · ${(data.workers?.queues || []).join(", ") || "no queues"}`],
        ["Storage", data.storage || "Unknown"],
      ];
      for (const [name, state] of entries) {
        const card = document.createElement("div");
        card.className = "engine";
        const title = document.createElement("strong");
        title.textContent = name;
        const value = document.createElement("span");
        value.textContent = state;
        card.append(title, value);
        statusGrid.append(card);
      }
    } catch (error) {
      connection.className = "notice error";
      connection.textContent = error.message;
      statusGrid.replaceChildren();
    }
  }

  async function loadReferenceData() {
    const [workflowResult, voiceResult] = await Promise.allSettled([
      api("/api/v1/workflows"),
      api("/api/v1/audio/voices"),
    ]);
    if (workflowResult.status === "fulfilled") {
      workflows = workflowResult.value;
      populateWorkflows();
    } else {
      showMessage(document.querySelector("#image-result"), workflowResult.reason.message, true);
    }
    if (voiceResult.status === "fulfilled") {
      voices = voiceResult.value.voices || [];
      voiceDetails = voiceResult.value.details || voices.map((id) => ({ id, language: "" }));
      fillSelect(
        document.querySelector("#language-select"),
        (voiceResult.value.languages || []).map((l) => [l.code, `${l.name} · ${l.voices}`]),
        "All languages",
      );
      populateVoices();
    } else {
      showMessage(document.querySelector("#audio-result"), voiceResult.reason.message, true);
    }
    const [profileResult, jobsResult] = await Promise.allSettled([refreshProfiles(), refreshJobs()]);
    if (profileResult.status === "rejected") showMessage(document.querySelector("#profile-list"), profileResult.reason.message, true);
    if (jobsResult.status === "rejected") showMessage(document.querySelector("#job-list"), jobsResult.reason.message, true);
  }

  async function submitJson(form, path, fields, target, label, extra = {}) {
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
      const body = fieldsToJson(form, fields);
      const profile = selectedProfile(form);
      if (profile) body.profile = profile;
      Object.assign(body, extra);
      const result = await api(path, { method: "POST", body: JSON.stringify(body) });
      await renderResult(target, result, label);
      if (result?.status_url) pollJob(result.id, target, label);
      refreshJobs().catch((error) => showMessage(document.querySelector("#job-list"), error.message, true));
    } catch (error) {
      showMessage(target, error.message, true);
    } finally {
      button.disabled = false;
    }
  }

  document.querySelectorAll(".tab").forEach((tab) => tab.addEventListener("click", () => {
    document.querySelectorAll(".tab, .panel").forEach((element) => element.classList.remove("active"));
    tab.classList.add("active");
    document.querySelector(`#${tab.dataset.panel}`).classList.add("active");
  }));

  document.querySelector("#auth-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    sessionStorage.setItem("jarvis-api-key", apiKeyInput.value.trim());
    await refreshStatus();
    if (apiKeyInput.value.trim()) {
      try {
        await loadReferenceData();
        connection.textContent += " Reference data loaded.";
      } catch (error) {
        showMessage(connection, error.message, true);
      }
    }
  });
  document.querySelector("#refresh-status").addEventListener("click", refreshStatus);
  document.querySelector("#refresh-profiles").addEventListener("click", () => refreshProfiles().catch((error) => showMessage(document.querySelector("#profile-list"), error.message, true)));
  document.querySelector("#refresh-jobs").addEventListener("click", () => refreshJobs().catch((error) => showMessage(document.querySelector("#job-list"), error.message, true)));

  document.querySelector("#chat-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    submitJson(form, "/api/v1/chat", ["prompt", "model", "system"], document.querySelector("#chat-result"), "Chat response", {
      ...(data.has("async") ? { async: true } : {}),
      ...(data.get("think") ? { think: data.get("think") === "true" } : {}),
    });
  });
  document.querySelector("#image-form").addEventListener("submit", (event) => {
    event.preventDefault();
    submitJson(event.currentTarget, "/api/v1/images/generate", ["prompt", "negative_prompt", "template", "width", "height", "steps", "cfg", "seed"], document.querySelector("#image-result"), "Image job");
  });
  document.querySelector("#video-form").addEventListener("submit", (event) => {
    event.preventDefault();
    submitJson(event.currentTarget, "/api/v1/videos/generate", ["prompt", "template", "frames", "fps", "width", "height"], document.querySelector("#video-result"), "Video job");
  });
  document.querySelector("#short-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const scenes = String(new FormData(event.currentTarget).get("scenes") || "").split("\n").map((s) => s.trim()).filter(Boolean);
    submitJson(event.currentTarget, "/api/v1/videos/short", ["prompt", "script", "voice_profile", "voice", "language", "seconds", "steps", "music", "music_profile", "music_prompt", "music_db", "seed"],
      document.querySelector("#short-result"), "Short video job", scenes.length ? { scenes } : {});
  });
  document.querySelector("#music-form").addEventListener("submit", (event) => {
    event.preventDefault();
    submitJson(event.currentTarget, "/api/v1/music/generate", ["prompt", "lyrics", "template", "duration", "bpm", "key", "language", "seed", "audio_codes"], document.querySelector("#music-result"), "Music job");
  });
  function populateVoices() {
    const language = document.querySelector("#language-select").value;
    const terms = document.querySelector("#voice-search").value.toLowerCase().split(/\s+/).filter(Boolean);
    const shown = voiceDetails.filter((v) => (!language || v.language === language)
      && terms.every((t) => `${v.id} ${v.language} ${v.gender || ""}`.toLowerCase().includes(t)));
    const label = (v) => {
      const engine = v.id.startsWith("kokoro:") ? "Kokoro" : "Piper";
      const name = v.id.startsWith("kokoro:") ? v.id.slice("kokoro:".length) : v.id;
      const extra = [language ? "" : v.language, v.gender || ""].filter(Boolean).join(", ");
      return `${engine} · ${name}${extra ? ` (${extra})` : ""}`;
    };
    fillSelect(document.querySelector("#voice-select"), shown.map((v) => [v.id, label(v)]),
      `${language ? "Default for this language" : "Server default"} · ${shown.length} voice${shown.length === 1 ? "" : "s"}`);
    document.querySelector("#voice-select").options[0].selected = true;
  }
  document.querySelector("#language-select").addEventListener("change", populateVoices);
  document.querySelector("#voice-search").addEventListener("input", populateVoices);

  // "af_bella" stands for "kokoro:af_bella" when only the latter is installed
  function voiceName(name) {
    return !voices.includes(name) && voices.includes(`kokoro:${name}`) ? `kokoro:${name}` : name;
  }

  function dialogueLines(text) {
    return text.split("\n").map((line) => line.trim()).filter(Boolean).map((line, index) => {
      const cut = line.indexOf(": ");
      if (cut < 1) throw new Error(`Line ${index + 1}: write it as "voice: text"`);
      const voice = voiceName(line.slice(0, cut).trim());
      if (voices.length && !voices.includes(voice)) throw new Error(`Line ${index + 1}: unknown voice "${voice}"`);
      return { voice, text: line.slice(cut + 2).trim() };
    });
  }

  document.querySelector("#tts-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const target = document.querySelector("#audio-result");
    const text = form.elements.text.value;
    const chosen = [...form.elements.voice.selectedOptions].map((option) => option.value).filter(Boolean);
    let extra;
    try {
      if (form.elements.dialogue.checked) extra = { lines: dialogueLines(text) };
      else if (chosen.length > 1) extra = { text, voices: chosen };
      else extra = chosen.length ? { text, voice: chosen[0] } : { text };
      const language = form.elements.language.value;
      if (language && !extra.voice && !extra.voices) extra.language = language;
    } catch (error) {
      showMessage(target, error.message, true);
      return;
    }
    submitJson(form, "/api/v1/audio/synthesize", [], target, "Speech synthesis job", extra);
  });

  document.querySelector("#edit-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
      const data = new FormData(form);
      const body = new FormData();
      for (const name of ["image", "prompt", "negative_prompt", "denoise", "profile"]) {
        const value = data.get(name);
        if (value instanceof File ? value.size > 0 : String(value || "").trim()) body.append(name, value);
      }
      const result = await api("/api/v1/images/edit", { method: "POST", body });
      await renderResult(document.querySelector("#image-result"), result, "Image edit job");
      pollJob(result.id, document.querySelector("#image-result"), "Image edit result");
      refreshJobs().catch((error) => showMessage(document.querySelector("#job-list"), error.message, true));
    } catch (error) {
      showMessage(document.querySelector("#image-result"), error.message, true);
    } finally {
      button.disabled = false;
    }
  });

  document.querySelector("#stt-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
      const data = new FormData(form);
      const body = new FormData();
      for (const name of ["file", "language", "task", "model", "profile"]) {
        const value = data.get(name);
        if (value instanceof File ? value.size > 0 : String(value || "").trim()) body.append(name, value);
      }
      const result = await api("/api/v1/audio/transcribe", { method: "POST", body });
      await renderResult(document.querySelector("#audio-result"), result, "Transcription job");
      pollJob(result.id, document.querySelector("#audio-result"), "Transcription result");
      refreshJobs().catch((error) => showMessage(document.querySelector("#job-list"), error.message, true));
    } catch (error) {
      showMessage(document.querySelector("#audio-result"), error.message, true);
    } finally {
      button.disabled = false;
    }
  });

  document.querySelector("#profile-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
      const data = new FormData(form);
      let settings;
      try {
        settings = JSON.parse(data.get("settings"));
      } catch {
        throw new Error("Settings must be valid JSON.");
      }
      const result = await api("/api/v1/profiles", {
        method: "POST",
        body: JSON.stringify({
          name: data.get("name"),
          engine: data.get("engine"),
          model: data.get("model") || null,
          settings,
          training: data.has("training"),
        }),
      });
      await renderResult(document.querySelector("#profile-result"), result, "Created profile");
      await refreshProfiles();
    } catch (error) {
      showMessage(document.querySelector("#profile-result"), error.message, true);
    } finally {
      button.disabled = false;
    }
  });

  refreshStatus();
  if (savedKey) {
    Promise.all([refreshStatus(), loadReferenceData()]).catch((error) => {
      connection.className = "notice error";
      connection.textContent = error.message;
    });
  }
})();
