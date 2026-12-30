import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  Outlet,
  createRootRouteWithContext,
  useRouter,
  HeadContent,
  Scripts,
  type ErrorComponentProps,
} from "@tanstack/react-router";
import { useEffect, type ReactNode } from "react";

import appCss from "../styles.css?url";
import { reportLovableError } from "../lib/lovable-error-reporting";
import { AuthProvider } from "../lib/auth-context";
import { SiteNav } from "../components/marketing/SiteNav";
import { SiteFooter } from "../components/marketing/SiteFooter";
import { SetupErrorBanner } from "../components/app/SetupErrorBanner";
import { Toaster } from "../components/ui/sonner";

function NotFoundComponent() {
  return (
    <div className="flex min-h-screen items-center justify-center bg-background px-4">
      <div className="max-w-md text-center">
        <p className="eyebrow">Error 404</p>
        <h1 className="mt-3 text-6xl font-black">Page not found</h1>
        <p className="mt-4 text-sm text-muted-foreground">
          The page you're looking for doesn't exist.
        </p>
        <a
          href="/"
          className="mt-6 inline-flex items-center gap-2 bg-leo px-5 py-3 text-sm font-semibold text-leo-foreground hover:brightness-110"
        >
          Return home <span>›</span>
        </a>
      </div>
    </div>
  );
}

function ErrorComponent({ error, reset }: ErrorComponentProps) {
  const router = useRouter();
  useEffect(() => {
    const err = error instanceof Error ? error : new Error(String(error));
    console.error(err);
    reportLovableError(err, { boundary: "tanstack_root_error_component" });
  }, [error]);
  return (
    <div className="flex min-h-screen items-center justify-center bg-background px-4">
      <div className="max-w-md text-center">
        <p className="eyebrow">System error</p>
        <h1 className="mt-3 text-4xl font-black">This page didn't load</h1>
        <p className="mt-4 text-sm text-muted-foreground">Something went wrong on our end.</p>
        <div className="mt-6 flex justify-center gap-3">
          <button
            onClick={() => {
              router.invalidate();
              reset();
            }}
            className="bg-leo px-5 py-3 text-sm font-semibold text-leo-foreground"
          >
            Try again
          </button>
          <a href="/" className="border border-border px-5 py-3 text-sm font-semibold">
            Go home
          </a>
        </div>
      </div>
    </div>
  );
}

export const Route = createRootRouteWithContext<{ queryClient: QueryClient }>()({
  head: () => {
    const siteUrl =
      (import.meta.env.VITE_SITE_URL as string | undefined)?.replace(/\/$/, "") ||
      "https://leoai-git-main-sivabalajihyper2006-3695s-projects.vercel.app";
    const googleVerification = (
      import.meta.env.VITE_GOOGLE_SITE_VERIFICATION as string | undefined
    )?.trim();
    const bingVerification = (
      import.meta.env.VITE_BING_SITE_VERIFICATION as string | undefined
    )?.trim();
    const structuredData = {
      "@context": "https://schema.org",
      "@graph": [
        {
          "@type": "Organization",
          name: "LEO AI",
          url: siteUrl,
          description:
            "Local-first AI runtime and semantic compute optimization engine for Intel CPU + integrated GPU systems.",
          sameAs: ["https://github.com/SIVABALAJISleo/LEO"],
        },
        {
          "@type": "SoftwareApplication",
          name: "LEO AI",
          applicationCategory: "DeveloperApplication",
          operatingSystem: "Windows 11, Linux",
          url: siteUrl,
          description:
            "Offline-first AI inference, semantic memory, knowledge graph, and contract-verified optimization runtime.",
        },
      ],
    };

    const meta: Array<Record<string, string>> = [
      { charSet: "utf-8" },
      { name: "viewport", content: "width=device-width, initial-scale=1" },
      { title: "LEO AI — Local-first AI runtime for commodity hardware" },
      {
        name: "description",
        content:
          "LEO AI is a research-focused local-first AI assistant and inference runtime that maximizes AI performance on ordinary Intel CPU + iGPU systems.",
      },
      { property: "og:title", content: "LEO AI — Local-first AI runtime" },
      {
        property: "og:description",
        content:
          "Fast, private, offline AI on commodity hardware. Contract-verified optimization on Intel CPU + iGPU.",
      },
      { property: "og:type", content: "website" },
      { property: "og:url", content: siteUrl },
      { name: "twitter:card", content: "summary_large_image" },
    ];
    if (googleVerification) {
      meta.push({ name: "google-site-verification", content: googleVerification });
    }
    if (bingVerification) {
      meta.push({ name: "msvalidate.01", content: bingVerification });
    }

    return {
      meta,
      links: [
        { rel: "stylesheet", href: appCss },
        { rel: "icon", href: "/favicon.ico", type: "image/x-icon" },
        { rel: "preconnect", href: "https://fonts.googleapis.com" },
        { rel: "preconnect", href: "https://fonts.gstatic.com", crossOrigin: "anonymous" },
        {
          rel: "preload",
          as: "style",
          href: "https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Space+Grotesk:wght@500;600;700&display=optional",
        },
        {
          rel: "stylesheet",
          href: "https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Space+Grotesk:wght@500;600;700&display=optional",
        },
      ],
      scripts: [
        {
          type: "application/ld+json",
          children: JSON.stringify(structuredData),
        },
      ],
    };
  },
  shellComponent: RootShell,
  component: RootComponent,
  notFoundComponent: NotFoundComponent,
  errorComponent: ErrorComponent,
});

function RootShell({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <head>
        <HeadContent />
      </head>
      <body>
        {children}
        <Scripts />
      </body>
    </html>
  );
}

function RootComponent() {
  const { queryClient } = Route.useRouteContext();
  useEffect(() => {
    void import("../lib/web-vitals").then((m) => m.initWebVitals());
    void import("../lib/clarity").then((m) => m.initClarity());
  }, []);

  return (
    <QueryClientProvider client={queryClient}>
      <AuthProvider>
        <div className="min-h-screen flex flex-col bg-background">
          <SetupErrorBanner />
          <SiteNav />
          <main className="flex-1">
            <Outlet />
          </main>
          <SiteFooter />
        </div>
        <Toaster />
      </AuthProvider>
    </QueryClientProvider>
  );
}
