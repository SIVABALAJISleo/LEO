import { shouldSendKind } from "./telemetry-prefs";

let installed = false;

/**
 * Lazily injects Microsoft Clarity only when VITE_CLARITY_PROJECT_ID is set
 * and the user has not opted out of non-essential telemetry.
 */
export function initClarity() {
  if (installed || typeof window === "undefined" || typeof document === "undefined") return;
  const projectId = (import.meta.env.VITE_CLARITY_PROJECT_ID as string | undefined)?.trim();
  if (!projectId || !/^[a-zA-Z0-9]{4,32}$/.test(projectId)) return;
  if (!shouldSendKind("web-vital")) return;

  installed = true;
  const w = window as unknown as {
    clarity?: ((...args: unknown[]) => void) & { q?: unknown[][] };
  };
  if (!w.clarity) {
    const stub = function (...args: unknown[]) {
      (stub.q = stub.q || []).push(args);
    } as ((...args: unknown[]) => void) & { q?: unknown[][] };
    w.clarity = stub;
  }

  const script = document.createElement("script");
  script.async = true;
  script.src = `https://www.clarity.ms/tag/${encodeURIComponent(projectId)}`;
  document.head.appendChild(script);
}
