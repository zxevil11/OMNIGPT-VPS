export interface OmniGPTConfig {
  baseURL?: string;
  apiKey?: string;
  defaultModel?: string;
  maxRetries?: number;
  fetch?: typeof fetch;
}

export interface ChatMessage {
  role: "system" | "user" | "assistant" | "tool";
  content: string | Array<Record<string, unknown>>;
}

export interface RateLimitInfo {
  limit: number | null;
  remaining: number | null;
  reset: string | null;
}

export interface ChatCompletionResult {
  id: string;
  model: string;
  text: string;
  finishReason: string;
  usage: {
    prompt_tokens: number;
    completion_tokens: number;
    total_tokens: number;
  };
  requestId: string | null;
  worker: string | null;
  latencyMs: number | null;
  rateLimit: RateLimitInfo;
  raw: Record<string, unknown>;
}

export class OmniGPTError extends Error {
  status: number | null;
  code: string | null;
  requestId: string | null;
  retryAfter: number | null;
  constructor(message: string, opts?: { status?: number | null; code?: string | null; requestId?: string | null; retryAfter?: number | null });
}

export class OmniGPT {
  baseURL: string;
  apiKey: string;
  defaultModel: string;
  constructor(config?: OmniGPTConfig);
  health(): Promise<Record<string, unknown>>;
  models(): Promise<Array<{ id: string; object: string; owned_by: string }>>;
  usage(): Promise<Record<string, unknown>>;
  chatCompletions(messages: ChatMessage[], options?: { model?: string; temperature?: number; maxTokens?: number; [key: string]: unknown }): Promise<ChatCompletionResult>;
  chat(prompt: string, options?: { system?: string; model?: string; [key: string]: unknown }): Promise<ChatCompletionResult>;
  chatStream(promptOrMessages: string | ChatMessage[], options?: { system?: string; model?: string; [key: string]: unknown }): AsyncGenerator<string, void, unknown>;
}

export default OmniGPT;
