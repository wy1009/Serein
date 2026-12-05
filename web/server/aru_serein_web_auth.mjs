import { createHash, timingSafeEqual } from "node:crypto";
import { readFileSync } from "node:fs";

const inboxDigest = /^\s*INBOX_DIGEST\s*=\s*["']?([a-f0-9]{64})["']?\s*$/m;

export function hasAruCredentials(filename) {
  try {
    return inboxDigest.test(readFileSync(filename, "utf8"));
  } catch {
    return false;
  }
}

// Match aru_portal.authorized, including passwords containing colons or UTF-8.
export function requireWebAuth(request, response, filename) {
  let expected;
  try {
    const config = readFileSync(filename, "utf8");
    const match = inboxDigest.exec(config);
    if (!match) throw new Error("Missing backup login digest");
    expected = Buffer.from(match[1], "hex");
  } catch {
    response.writeHead(503, { "Cache-Control": "no-store" });
    response.end();
    return false;
  }

  const basic = /^Basic ([A-Za-z0-9+/]+=*)$/i.exec(request.headers.authorization || "");
  if (basic) {
    const credentials = Buffer.from(basic[1], "base64");
    if (credentials.toString("base64") === basic[1] && credentials.subarray(0, 4).equals(Buffer.from("aru:"))) {
      const actual = createHash("sha256").update(credentials.subarray(4)).digest();
      if (timingSafeEqual(actual, expected)) return true;
    }
  }
  response.writeHead(401, {
    "WWW-Authenticate": 'Basic realm="Aru Backup", charset="UTF-8"',
    "Cache-Control": "no-store",
  });
  response.end();
  return false;
}

// The browser is authenticated only on the Serein web surface. MCP still uses requireWebAuth.
export async function requireBrowserAuth(request, response, filename) {
  const cookieName = "__Secure-aru_web=";
  const cookies = (request.headers.cookie || "").split(";").map(piece => piece.trim());
  const session = cookies.find(piece => piece.startsWith(cookieName));
  if (session) {
    const rest = cookies.filter(piece => !piece.startsWith(cookieName)).join("; ");
    if (rest) request.headers.cookie = rest;
    else delete request.headers.cookie;
  }
  const html = request.method === "GET" && (request.headers.accept || "").includes("text/html");
  const auth = request.headers.authorization;
  const https = request.socket.encrypted || request.headers["x-forwarded-proto"] === "https";
  if (https && request.url.startsWith("/__serein/") && (session || (html && auth))) {
    const headers = { "X-Forwarded-Proto": "https", Accept: html ? "text/html" : "application/json" };
    if (session) headers.Cookie = session;
    if (auth) headers.Authorization = auth;
    try {
      const result = await fetch("http://127.0.0.1:19148/_internal/aru-web-session", {
        headers, redirect: "error", signal: AbortSignal.timeout(2000),
      });
      await result.body?.cancel();
      if (result.status === 204) {
        const issued = result.headers.getSetCookie();
        if (issued.length) response.setHeader("Set-Cookie", issued);
        return true;
      }
    } catch {
      // A portal restart must not interrupt password login on the Serein site.
    }
  }
  return requireWebAuth(request, response, filename);
}
