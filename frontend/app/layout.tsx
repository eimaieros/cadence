import type { Metadata, Viewport } from "next";
import "@fontsource-variable/bricolage-grotesque/opsz.css";
import "@fontsource-variable/inter";
import "@fontsource-variable/jetbrains-mono";
import "./globals.css";

export const metadata: Metadata = {
  title: "Cadence — practice interviews that answer back",
  description:
    "Run a technical practice interview with an interviewer that follows up on what you actually said, then read an evidence-based scorecard.",
};

export const viewport: Viewport = {
  themeColor: "#16181c",
  width: "device-width",
  initialScale: 1,
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body className="min-h-screen antialiased">
        {process.env.NEXT_PUBLIC_DEMO === "1" && (
          <aside
            aria-label="About this demo"
            className="bg-[#16181c] px-4 py-2 text-center font-mono text-[0.72rem] tracking-wide text-white/80"
          >
            A demo that runs in your browser, with a scripted interviewer. Register with any
            email: nothing leaves this tab.{" "}
            <a className="underline" href="https://github.com/eimaieros/cadence">
              Source on GitHub
            </a>
          </aside>
        )}
        {children}
      </body>
    </html>
  );
}
