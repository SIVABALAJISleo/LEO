import { createFileRoute, Link } from "@tanstack/react-router";

const services = [
  {
    title: "Local LLM Inference & Quantization",
    summary:
      "Run ternary, INT4, and packed GGUF/safetensors models locally on Intel CPU + integrated GPU with zero dedicated GPU required.",
    deliverables: [
      "LEO-ZeroBit AVX2 VPSHUFB ternary kernels",
      "LEO-VecLUT 1.60 bpw token-contiguous LUT",
      "Out-of-core NVMe streaming via leo-in-c",
    ],
  },
  {
    title: "Contract-Verified Optimization",
    summary:
      "Eliminate redundant work before execution while preserving mathematical and application correctness contracts.",
    deliverables: [
      "LEO-BitPlane certified exact FP16 pruning",
      "Z3 SMT UNSAT invariant proofs",
      "Automated honesty guard & benchmark registry",
    ],
  },
  {
    title: "Heterogeneous CPU + iGPU Acceleration",
    summary:
      "Coordinate hybrid P-cores, E-cores, and Intel UHD Gen12 Xe-LP (48 EUs) via OpenCL C 1.2, SPIR-V, and Level Zero.",
    deliverables: [
      "Two-Tier Semantic Virtual GPU (LEO-VGPU)",
      "Roofline-gated hybrid dispatch",
      "Two-pathway P/E-core reservoir scheduling",
    ],
  },
  {
    title: "PTX Lifting & API Routing",
    summary:
      "Translate compatible CUDA PTX 8.x compute kernels and proprietary API contracts into portable AVX2, OpenCL, and SPIR-V.",
    deliverables: [
      "Static PTX SSA lifter & binary SPIR-V output",
      "Contract-equivalent cuBLAS / cuDNN / OptiX routing",
      "Ozaki FP64-via-FP32 high-precision emulation",
    ],
  },
  {
    title: "Media Transcoding & Ray Tracing",
    summary:
      "Unlock untouched on-die Intel Quick Sync Video hardware encoding and AVX2 SAH-BVH path tracing with denoising.",
    deliverables: [
      "H.264 / HEVC Quick Sync pipelines with PSNR/SSIM checks",
      "AVX2 SAH-BVH + A-Trous denoising",
      "Temporal tile reuse & tetrahedral cage refit",
    ],
  },
  {
    title: "Enterprise Security & Local Privacy",
    summary:
      "Offline-first architecture keeping sensitive prompts, policy documents, and embeddings on your own hardware.",
    deliverables: [
      "RBAC + JWT auth with strict CORS & CSP headers",
      "Allowlisted document upload validation",
      "Signed webhook verification & audit provenance logs",
    ],
  },
];

export const Route = createFileRoute("/services")({
  head: () => ({
    meta: [
      { title: "Services & Capabilities — LEO AI" },
      {
        name: "description",
        content:
          "Engineering capabilities offered by LEO AI: local LLM inference, contract-verified optimization, CPU+iGPU acceleration, PTX lifting, QSV media, and offline privacy.",
      },
      { property: "og:title", content: "LEO AI Services & Capabilities" },
      {
        property: "og:description",
        content:
          "Software-only AI performance engineering, formal verification, and heterogeneous Intel CPU+iGPU runtime optimization.",
      },
    ],
  }),
  component: ServicesPage,
});

function ServicesPage() {
  return (
    <div className="mx-auto max-w-[1440px] px-6 py-24">
      <p className="eyebrow">Services & Capabilities</p>
      <h1 className="mt-3 max-w-4xl font-display text-5xl font-bold md:text-6xl">
        Practical software engineering for commodity hardware.
      </h1>
      <p className="mt-6 max-w-2xl text-lg text-muted-foreground leading-relaxed">
        Every capability is benchmarked against native baselines, audited for numerical parity, and
        built to run offline on standard CPU + integrated GPU systems.
      </p>

      <div className="mt-16 grid gap-px bg-border md:grid-cols-2 lg:grid-cols-3">
        {services.map((service) => (
          <article
            key={service.title}
            className="bg-background p-8 hover:bg-surface transition-colors"
          >
            <h2 className="font-display text-xl font-bold">{service.title}</h2>
            <p className="mt-3 text-sm text-muted-foreground leading-relaxed">{service.summary}</p>
            <ul className="mt-5 space-y-2 border-t border-border/60 pt-4 text-xs font-mono text-muted-foreground">
              {service.deliverables.map((item) => (
                <li key={item}>· {item}</li>
              ))}
            </ul>
          </article>
        ))}
      </div>

      <div className="mt-16 flex flex-wrap items-center gap-4 border-t border-border/60 pt-10">
        <Link
          to="/benchmarks"
          className="bg-leo px-5 py-3 text-sm font-semibold text-leo-foreground hover:brightness-110"
        >
          View verified benchmarks ›
        </Link>
        <Link
          to="/docs"
          className="border border-border px-5 py-3 text-sm font-semibold hover:border-leo"
        >
          Read documentation ›
        </Link>
      </div>
    </div>
  );
}
