import { createFileRoute, Link } from "@tanstack/react-router";

const targets = [
  {
    region: "On-Device / Air-Gapped",
    scope: "Windows 11 & Linux workstations and laptops",
    details:
      "Runs completely offline with LEO_OFFLINE=1 on Intel Core hybrid CPUs (AVX2/FMA/F16C) and Intel UHD integrated graphics. Zero outbound inference traffic.",
  },
  {
    region: "Self-Hosted Enterprise VPC",
    scope: "Customer-managed Kubernetes & bare-metal clusters",
    details:
      "Deploy the FastAPI orchestration backend, SQLite/PostgreSQL storage, and Row-Level-Secured Supabase schema inside your chosen compliance boundary (EU, India, US, APAC).",
  },
  {
    region: "Global Web Console",
    scope: "Static & SSR frontend via edge CDN",
    details:
      "The TanStack Start console deploys globally with HSTS, strict security headers, immutable hashed assets, and configurable backend API endpoints.",
  },
];

export const Route = createFileRoute("/deployment-regions")({
  head: () => ({
    meta: [
      { title: "Deployment Regions — LEO AI" },
      {
        name: "description",
        content:
          "Run LEO AI air-gapped on your own laptop, inside a self-hosted regional VPC, or paired with a globally distributed web console.",
      },
      { property: "og:title", content: "LEO AI Deployment Regions" },
      {
        property: "og:description",
        content:
          "Data-sovereign local-first execution across Windows 11, Linux, and customer-managed regional infrastructure.",
      },
    ],
  }),
  component: DeploymentRegionsPage,
});

function DeploymentRegionsPage() {
  return (
    <div className="mx-auto max-w-[1440px] px-6 py-24">
      <p className="eyebrow">Deployment & Availability</p>
      <h1 className="mt-3 max-w-4xl font-display text-5xl font-bold md:text-6xl">
        Runs wherever your data belongs.
      </h1>
      <p className="mt-6 max-w-2xl text-lg text-muted-foreground leading-relaxed">
        LEO AI is software-first and local-first. Instead of forcing traffic through a single cloud
        region, you can execute workloads directly on your own hardware or inside your preferred
        regional infrastructure.
      </p>

      <div className="mt-16 grid gap-px bg-border md:grid-cols-3">
        {targets.map((target) => (
          <article key={target.region} className="bg-background p-8">
            <div className="eyebrow">{target.scope}</div>
            <h2 className="mt-3 font-display text-2xl font-bold">{target.region}</h2>
            <p className="mt-4 text-sm text-muted-foreground leading-relaxed">{target.details}</p>
          </article>
        ))}
      </div>

      <div className="mt-16 border-t border-border/60 pt-10">
        <Link
          to="/services"
          className="inline-flex items-center gap-2 border border-border px-5 py-3 text-sm font-semibold hover:border-leo"
        >
          Explore services & capabilities ›
        </Link>
      </div>
    </div>
  );
}
