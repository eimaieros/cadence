import { DEMO_SESSION_IDS } from "@/lib/demo/server";

/* The demo is static files, so every id it may hand out needs a page. The normal
   build prerenders none. */
export function generateStaticParams() {
  return process.env.NEXT_PUBLIC_DEMO === "1" ? DEMO_SESSION_IDS.map((id) => ({ id })) : [];
}

export default function SessionLayout({ children }: { children: React.ReactNode }) {
  return children;
}
