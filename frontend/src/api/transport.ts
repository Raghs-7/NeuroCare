const base = "/api/v1/";

export class RequestError extends Error {
  constructor(readonly status: number) {
    super("Unable to complete request.");
  }
}

type Options = {
  method?: "POST" | "DELETE";
  body?: string | ArrayBuffer;
  signal?: AbortSignal;
  timeoutMs?: number;
  keepalive?: boolean;
};

export async function request(
  path: string,
  { timeoutMs = 20_000, signal, body, ...options }: Options = {},
  token?: string,
) {
  const deadline = AbortSignal.timeout(timeoutMs);
  const headers: Record<string, string> = {};
  if (token) headers.Authorization = "Bearer " + token;
  if (body !== undefined)
    headers["Content-Type"] =
      typeof body === "string" ? "application/json" : "audio/wav";
  const response = await fetch(base + path, {
    ...options,
    body,
    headers: token || body !== undefined ? headers : undefined,
    cache: "no-store",
    redirect: "error",
    signal: signal ? AbortSignal.any([deadline, signal]) : deadline,
  });
  if (!response.ok) throw new RequestError(response.status);
  return response;
}

export function scopedClient(
  token: string,
  routes: string[],
  onExpired?: () => void,
) {
  return async function load(path: string, options?: Options) {
    // Check the normalized path before attaching a visitor's or operator's token.
    const { pathname } = new URL(base + path, window.location.origin);
    if (
      !routes.some(
        (root) =>
          pathname === base + root || pathname.startsWith(base + root + "/"),
      )
    )
      throw new Error("Request outside client scope.");
    try {
      return await request(path, options, token);
    } catch (error) {
      if (
        !options?.signal?.aborted &&
        error instanceof RequestError &&
        error.status === 401
      )
        onExpired?.();
      throw error;
    }
  };
}

export type Client = ReturnType<typeof scopedClient>;
