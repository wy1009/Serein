import { useEffect, useState } from "react";

export function MemoryPrivacyButton({ id }) {
  const url = "/__serein/library-api/privacy/" + encodeURIComponent(id);
  const [status, setStatus] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    setStatus(null);
    setError("");
    fetch(url, { signal: controller.signal, cache: "no-store" }).then(async response => {
      if (!response.ok) throw Error();
      const data = await response.json();
      if (typeof data.private !== "boolean") throw Error();
      setStatus(data);
    }).catch(() => { if (!controller.signal.aborted) setError("隐私状态读取失败"); });
    return () => controller.abort();
  }, [url]);
  async function toggle() {
    setBusy(true);
    setError("");
    try {
      const response = await fetch(url, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ private: !status.private }),
      });
      if (!response.ok) throw Error();
      const data = await response.json();
      if (typeof data.private !== "boolean") throw Error();
      setStatus(data);
    } catch { setError("隐私设置保存失败"); }
    finally { setBusy(false); }
  }
  return <><button type="button" disabled={busy || !status} aria-pressed={status?.private === true}
    title="仅在与你私聊时召回" onClick={toggle}>{status?.private ? "已设为隐私" : "设为隐私"}</button>
    {status?.related_private && <small>关联的隐私记忆也会保护这条事件</small>}
    {error && <small role="alert">{error}</small>}</>;
}
