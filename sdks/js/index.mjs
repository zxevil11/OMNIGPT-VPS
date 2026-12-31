/**
 * Official zero-dependency JavaScript / TypeScript SDK for OmniGPT VPS API Gateway.
 * Works natively in Browsers, React, Next.js, Node.js 18+, Bun, and Deno.
 */

export class OmniGPTError extends Error {
  constructor(message, { status = null, code = null, requestId = null, retryAfter = null } = {}) {
    super(message);
    this.name = "OmniGPTError";
    this.status = status;
    this.code = code;
    this.requestId = requestId;
    this.retryAfter = retryAfter;
  }
}

function parseMeta(headers) {
  const get = (k) => (headers && typeof headers.get === "function" ? headers.get(k) : null);
  const limit = get("x-ratelimit-limit-requests");
  const remaining = get("x-ratelimit-remaining-requests");
  const latency = get("x-omnigpt-latency-ms");
  return {
    requestId: get("x-request-id"),
    worker: get("x-omnigpt-worker"),
    latencyMs: latency ? Number(latency) : null,
    rateLimit: {
      limit: limit !== null ? Number(limit) : null,
      remaining: remaining !== null ? Number(remaining) : null,
      reset: get("x-ratelimit-reset-requests"),
    },
  };
}

async function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export class OmniGPT {
  /**
   * @param {object} config
   * @param {string} config.baseURL - e.g. "http://your-vps:8000"
   * @param {string} config.apiKey - e.g. "sk-omni_..."
   * @param {string} [config.defaultModel="omnigpt-browser"]
   * @param {number} [config.maxRetries=2]
   * @param {typeof fetch} [config.fetch]
   */
  constructor({ baseURL = "http://127.0.0.1:8000", apiKey = "", defaultModel = "omnigpt-browser", maxRetries = 2, fetch: customFetch = null } = {}) {
    let url = String(baseURL || "http://127.0.0.1:8000").replace(/\/+$/, "");
    if (url.endsWith("/v1")) url = url.slice(0, -3);
    this.baseURL = url;
    this.apiKey = apiKey || "";
    this.defaultModel = defaultModel;
    this.maxRetries = Math.max(0, Number(maxRetries) || 0);
    this._fetch = customFetch || globalThis.fetch.bind(globalThis);
  }

  _headers(extra = {}) {
    const h = {
      Accept: "application/json",
      "Content-Type": "application/json",
      ...extra,
    };
    if (this.apiKey) h.Authorization = `Bearer ${this.apiKey}`;
    return h;
  }

  async _requestJSON(method, path, body = null) {
    const url = `${this.baseURL}${path}`;
    for (let attempt = 0; attempt <= this.maxRetries; attempt++) {
      let res;
      try {
        res = await this._fetch(url, {
          method,
          headers: this._headers(),
          body: body !== null ? JSON.stringify(body) : undefined,
        });
      } catch (err) {
        if (attempt < this.maxRetries) {
          await sleep(1000 * (attempt + 1));
          continue;
        }
        throw new OmniGPTError(`Network error calling ${url}: ${err.message || err}`);
      }

      if ((res.status === 429 || res.status === 503) && attempt < this.maxRetries) {
        const retryAfter = Number(res.headers.get("retry-after")) || 1.5 * (attempt + 1);
        await sleep(Math.min(retryAfter, 15) * 1000);
        continue;
      }

      const meta = parseMeta(res.headers);
      let data = null;
      try {
        data = await res.json();
      } catch {
        data = null;
      }

      if (!res.ok) {
        const msg =
          data?.error?.message ||
          (typeof data?.detail === "string" ? data.detail : null) ||
          `HTTP ${res.status} ${res.statusText}`;
        const retryAfter = res.headers.get("retry-after") ? Number(res.headers.get("retry-after")) : null;
        throw new OmniGPTError(msg, {
          status: res.status,
          code: data?.error?.code || null,
          requestId: meta.requestId,
          retryAfter,
        });
      }

      return { data, meta };
    }
    throw new OmniGPTError("Request exhausted retries");
  }

  async health() {
    const { data } = await this._requestJSON("GET", "/healthz");
    return data;
  }

  async models() {
    const { data } = await this._requestJSON("GET", "/v1/models");
    return data.data || [];
  }

  async usage() {
    const { data } = await this._requestJSON("GET", "/v1/usage");
    return data;
  }

  async chatCompletions(messages, { model = this.defaultModel, temperature, maxTokens, ...extra } = {}) {
    const payload = { model, messages, stream: false, ...extra };
    if (temperature !== undefined) payload.temperature = temperature;
    if (maxTokens !== undefined) payload.max_tokens = maxTokens;

    const { data, meta } = await this._requestJSON("POST", "/v1/chat/completions", payload);
    const first = data?.choices?.[0] || {};
    const text = String(first?.message?.content || "").trim();
    return {
      id: data?.id || "",
      model: data?.model || model,
      text,
      finishReason: first?.finish_reason || "stop",
      usage: data?.usage || { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 },
      ...meta,
      raw: data,
    };
  }

  async chat(prompt, { system, model = this.defaultModel, ...extra } = {}) {
    const messages = [];
    if (system) messages.push({ role: "system", content: system });
    messages.push({ role: "user", content: prompt });
    return this.chatCompletions(messages, { model, ...extra });
  }

  async *chatStream(promptOrMessages, { system, model = this.defaultModel, ...extra } = {}) {
    const messages = Array.isArray(promptOrMessages)
      ? promptOrMessages
      : [
          ...(system ? [{ role: "system", content: system }] : []),
          { role: "user", content: String(promptOrMessages) },
        ];

    const res = await this._fetch(`${this.baseURL}/v1/chat/completions`, {
      method: "POST",
      headers: this._headers({ Accept: "text/event-stream" }),
      body: JSON.stringify({ model, messages, stream: true, ...extra }),
    });

    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const d = await res.json();
        msg = d?.error?.message || d?.detail || msg;
      } catch {}
      throw new OmniGPTError(msg, { status: res.status, requestId: res.headers.get("x-request-id") });
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split(/\r?\n/);
      buffer = lines.pop() || "";
      for (const rawLine of lines) {
        const line = rawLine.trim();
        if (!line.startsWith("data: ")) continue;
        const payload = line.slice(6).trim();
        if (payload === "[DONE]") return;
        try {
          const parsed = JSON.parse(payload);
          const content = parsed?.choices?.[0]?.delta?.content;
          if (content) yield content;
        } catch {}
      }
    }
  }
}

export default OmniGPT;
