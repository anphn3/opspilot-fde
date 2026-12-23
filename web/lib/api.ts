// Thin typed client for the OpsPilot API. Every authorization decision is the API's: the dashboard only
// forwards the bearer token of the persona the operator is signed in as.

export const API_URL = (process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000").replace(/\/+$/, "");

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: unknown;

  constructor(status: number, code: string, message: string, details?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

interface RequestOptions {
  token?: string | null;
  method?: "GET" | "POST";
  body?: unknown;
  signal?: AbortSignal;
  headers?: Record<string, string>;
}

function parse(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

function errorFrom(status: number, statusText: string, data: unknown): ApiError {
  if (data && typeof data === "object") {
    const body = data as { error?: unknown; message?: unknown; details?: unknown; detail?: unknown };
    if (typeof body.error === "string" && typeof body.message === "string") {
      return new ApiError(status, body.error, body.message, body.details);
    }
    if (Array.isArray(body.detail)) {
      // FastAPI request validation: [{loc, msg, type}, ...]
      const message = body.detail
        .map((item) => {
          const entry = item as { loc?: unknown[]; msg?: string };
          const where = Array.isArray(entry.loc) ? entry.loc.slice(1).join(".") : "";
          return where ? `${where}: ${entry.msg ?? "invalid"}` : (entry.msg ?? "invalid");
        })
        .join("; ");
      return new ApiError(status, "request_invalid", message, body.detail);
    }
    if (typeof body.detail === "string") {
      return new ApiError(status, `http_${status}`, body.detail);
    }
  }
  return new ApiError(status, `http_${status}`, statusText || `HTTP ${status}`);
}

/** The raw response, for event streams and downloads. Anything but a 2xx is thrown as an ApiError. */
export async function apiRequest(path: string, options: RequestOptions = {}): Promise<Response> {
  const headers: Record<string, string> = { Accept: "application/json", ...options.headers };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  if (options.token) headers.Authorization = `Bearer ${options.token}`;
  let response: Response;
  try {
    response = await fetch(`${API_URL}${path}`, {
      method: options.method ?? (options.body === undefined ? "GET" : "POST"),
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      cache: "no-store",
      signal: options.signal,
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new ApiError(
      0,
      "api_unreachable",
      `Cannot reach the OpsPilot API at ${API_URL}. Start it with \`make serve\` or \`docker compose up\`.`,
    );
  }
  if (!response.ok) throw errorFrom(response.status, response.statusText, parse(await response.text()));
  return response;
}

export async function readJson<T>(response: Response): Promise<T> {
  const text = await response.text();
  return (text ? parse(text) : null) as T;
}

export async function apiFetch<T>(path: string, options: RequestOptions = {}): Promise<T> {
  return readJson<T>(await apiRequest(path, options));
}

export function describeError(error: unknown): { title: string; message: string; code: string } {
  if (error instanceof ApiError) {
    const message = error.message;
    const lower = message.toLowerCase();
    if (lower.includes("separation of duties")) return { title: "Separation of duties", message, code: error.code };
    if (lower.includes("exceeds the approval limit")) return { title: "Approval limit exceeded", message, code: error.code };
    if (lower.includes("no approval authority")) return { title: "No approval authority", message, code: error.code };
    if (error.code === "api_unreachable") return { title: "API unreachable", message, code: error.code };
    if (error.status === 401) return { title: "Not signed in", message, code: error.code };
    if (error.status === 403) return { title: "Not permitted", message, code: error.code };
    if (error.status === 404) return { title: "Not found", message, code: error.code };
    if (error.status === 409) return { title: "Conflict", message, code: error.code };
    if (error.status === 422) return { title: "Rejected input", message, code: error.code };
    return { title: `Request failed (${error.status})`, message, code: error.code };
  }
  if (error instanceof Error) return { title: "Unexpected error", message: error.message, code: "client_error" };
  return { title: "Unexpected error", message: String(error), code: "client_error" };
}
