import type { Credentials, Login } from "./contracts";
import { request, scopedClient } from "./transport";

export type Access = Required<Credentials>;

export async function login(
  username: string,
  password: string,
): Promise<Access> {
  const response = await request("auth/login", {
    method: "POST",
    body: JSON.stringify({ username, password } satisfies Login),
  });
  return response.json();
}

export function logout(token: string) {
  return request("auth/logout", { method: "POST", keepalive: true }, token);
}

export function teamClient(access: Access, onExpired: () => void) {
  return scopedClient(
    access.access_token,
    access.role === "doctor"
      ? ["reports"]
      : ["admin", "staff"].includes(access.role)
        ? ["operations"]
        : [],
    onExpired,
  );
}
