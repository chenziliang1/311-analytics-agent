import type React from "react"
import type { Metadata, Viewport } from "next"
import localFont from "next/font/local"
import { generateSEOMetadata } from "@/lib/seo/generateMetadata"
import { loadSite } from "@/lib/site/load"
import "./globals.css"

// Overpass is the open-source cut of Highway Gothic, the lettering on North
// American road signs; Public Sans is the US government's own interface face.
// Why a 311 tool dresses as street signage is written up at the top of
// `tailwind.config.ts`.
//
// The files are in `app/fonts`, each beside its licence (SIL Open Font
// License 1.1): the variable latin cuts, from the @fontsource-variable
// packages, 5.3.0. `next/font/google` fetched them from Google on every
// build, and a build failed whenever that fetch did.
const display = localFont({
  src: "./fonts/overpass-latin.woff2",
  variable: "--font-display",
  weight: "100 900",
  display: "swap",
})
const body = localFont({
  src: "./fonts/public-sans-latin.woff2",
  variable: "--font-body",
  weight: "100 900",
  display: "swap",
})
const mono = localFont({
  src: "./fonts/overpass-mono-latin.woff2",
  variable: "--font-mono",
  weight: "300 700",
  display: "swap",
})

const { seo } = loadSite()

export const metadata: Metadata = {
  ...generateSEOMetadata({
    title: seo.title,
    description: seo.description,
  }),
  icons: {
    icon: [
      { url: '/icon.png', type: 'image/png' },
    ],
    shortcut: '/icon.png',
    apple: '/icon.png',
  },
}

export const viewport: Viewport = {
  width: 'device-width',
  initialScale: 1,
}

export default function RootLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return (
    <html lang="en" className={`${display.variable} ${body.variable} ${mono.variable}`}>
      <body className="font-body antialiased">{children}</body>
    </html>
  )
}
