"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { IS_DEMO, api, auth } from "@/lib/api";

const LOOK =
  "bg-[color:var(--color-ink)] px-6 py-3 text-sm font-medium text-[color:var(--color-paper)] transition-opacity hover:opacity-90";

/** The way in. In the demo an account is only a few lines in this tab, so it
    makes one by itself instead of asking you to. */
export function Start() {
  const router = useRouter();
  const shape = { borderRadius: "var(--radius-card)" };
  if (!IS_DEMO) {
    return (
      <Link href="/login" className={LOOK} style={shape}>
        Start an interview
      </Link>
    );
  }

  async function enter() {
    if (!auth.get()) {
      auth.set(await api.register(`guest-${Date.now()}@example.com`, "only for this tab", "Guest"));
    }
    router.push("/sessions");
  }

  return (
    <button type="button" onClick={() => void enter()} className={LOOK} style={shape}>
      Start an interview
    </button>
  );
}
