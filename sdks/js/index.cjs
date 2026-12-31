"use strict";

/**
 * CommonJS entry point for OmniGPT JS SDK (Node.js 18+).
 */
class OmniGPTError extends Error {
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

class OmniGPT {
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
    const h = { Accept: "application/json", "Content-Type": "application/json", ...extra };
    if (this.apiKey) h.Authorization = `Bearer ${this.apiKey}`;
    return h;
  }

  async _requestJSON(method, path, body = null) {
    const url = `${this.baseURL}${path}`;
    for (let attempt = 0; attempt <= this.maxRetries; attempt++) {
      const res = await this._fetch(url, {
        method,
        headers: this._headers(),
        body: body !== null ? JSON.stringify(body) : undefined,
      });
      if ((res.status === 429 || res.status === 503) && attempt < this.maxRetries) {
        const retryAfter = Number(res.headers.get("retry-after")) || 1.5 * (attempt + 1);
        await new Promise((r) => setTimeout(r, Math.min(retryAfter, 15) * 1000));
        continue;
      }
      const meta = parseMeta(res.headers);
      let data = null;
      try { data = await res.json(); } catch {}
      if (!res.ok) {
        const msg = data?.error?.message || data?.detail || `HTTP ${res.status}`;
        throw new OmniGPTError(msg, { status: res.status, code: data?.error?.code || null, requestId: meta.requestId });
      }
      return { data, meta };
    }
    throw new OmniGPTError("Request exhausted retries");
  }

  async health() { return (await this._requestJSON("GET", "/healthz")).data; }
  async models() { return (await this._requestJSON("GET", "/v1/models")).data.data || []; }
  async usage() { return (await this._requestJSON("GET", "/v1/usage")).data; }

  async chatCompletions(messages, { model = this.defaultModel, ...extra } = {}) {
    const { data, meta } = await this._requestJSON("POST", "/v1/chat/completions", { model, messages, stream: false, ...extra });
    const first = data?.choices?.[0] || {};
    return {
      id: data?.id || "",
      model: data?.model || model,
      text: String(first?.message?.content || "").trim(),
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
}

module.exports = { OmniGPT, OmniGPTError, default: OmniGPT };
