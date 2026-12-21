import type { Metadata } from "next";
import "./globals.css";

// No font file is bundled (board CORE #184): the right to redistribute the
// CBTS Aeonik typeface in a public repository and its images is unverified.
// `--font-sans` in globals.css names Aeonik first, so a device with it installed
// still uses it; every other device falls back to Inter or the system sans-serif.

export const metadata: Metadata = {
  title: "CNA Platform — CBTS",
  description:
    "CBTS Cloud Network Assessment — multi-user assessment, analysis, and delivery platform",
};

export default function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en">
      <head>
        <meta name="color-scheme" content="light dark" />
      </head>
      <body className="min-h-screen antialiased">{children}</body>
    </html>
  );
}
