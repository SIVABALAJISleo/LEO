import { serve } from "https://deno.land/std@0.168.0/http/server.ts";
import { createClient } from "https://esm.sh/@supabase/supabase-js@2";
import { buildCorsHeaders } from "../_shared/cors.ts";

const VALID_PROVIDERS = ["stripe", "razorpay"] as const;
const VALID_PLANS = ["pro", "heavy", "enterprise"] as const;
const VALID_CYCLES = ["monthly", "yearly"] as const;

// Authoritative server-side pricing table (never trust client-supplied amounts)
const PLAN_PRICES_INR: Record<(typeof VALID_PLANS)[number], Record<(typeof VALID_CYCLES)[number], number>> = {
  pro: { monthly: 99900, yearly: 999000 },
  heavy: { monthly: 299900, yearly: 2999000 },
  enterprise: { monthly: 999900, yearly: 9999000 },
};

serve(async (req) => {
  const corsHeaders = buildCorsHeaders(req);
  if (req.method === "OPTIONS") {
    return new Response(null, { headers: corsHeaders });
  }

  try {
    const supabaseClient = createClient(
      Deno.env.get("SUPABASE_URL") ?? "",
      Deno.env.get("SUPABASE_SERVICE_ROLE_KEY") ?? "",
    );

    const authHeader = req.headers.get("Authorization");
    if (!authHeader || !authHeader.startsWith("Bearer ")) {
      return new Response(JSON.stringify({ error: "Unauthorized" }), {
        status: 401,
        headers: { ...corsHeaders, "Content-Type": "application/json" },
      });
    }

    const token = authHeader.slice(7).trim();
    const {
      data: { user },
      error: authError,
    } = await supabaseClient.auth.getUser(token);

    if (authError || !user) {
      return new Response(JSON.stringify({ error: "Invalid token" }), {
        status: 401,
        headers: { ...corsHeaders, "Content-Type": "application/json" },
      });
    }

    const url = new URL(req.url);
    const path = url.pathname.split("/").pop();

    // POST /payments/create-checkout — price computed strictly server-side
    if (req.method === "POST" && path === "create-checkout") {
      const body = await req.json();
      const { provider, plan, billing_cycle } = body;

      if (!VALID_PROVIDERS.includes(provider)) {
        return new Response(JSON.stringify({ error: "Invalid provider" }), {
          status: 400,
          headers: { ...corsHeaders, "Content-Type": "application/json" },
        });
      }
      if (!VALID_PLANS.includes(plan)) {
        return new Response(JSON.stringify({ error: "Invalid plan" }), {
          status: 400,
          headers: { ...corsHeaders, "Content-Type": "application/json" },
        });
      }
      if (!VALID_CYCLES.includes(billing_cycle)) {
        return new Response(JSON.stringify({ error: "Invalid billing cycle" }), {
          status: 400,
          headers: { ...corsHeaders, "Content-Type": "application/json" },
        });
      }

      const authoritativeAmount =
        PLAN_PRICES_INR[plan as (typeof VALID_PLANS)[number]][
          billing_cycle as (typeof VALID_CYCLES)[number]
        ];

      const { data: payment, error: paymentError } = await supabaseClient
        .from("payments")
        .insert({
          user_id: user.id,
          provider,
          plan,
          billing_cycle,
          amount: authoritativeAmount,
          currency: "INR",
          status: "pending",
        })
        .select()
        .single();

      if (paymentError) {
        console.error("Payment creation error:", paymentError);
        return new Response(JSON.stringify({ error: "Failed to create payment" }), {
          status: 500,
          headers: { ...corsHeaders, "Content-Type": "application/json" },
        });
      }

      return new Response(
        JSON.stringify({
          payment_id: payment.id,
          checkout_url: `/billing/checkout/${payment.id}`,
          provider,
          amount: authoritativeAmount,
          currency: "INR",
        }),
        { headers: { ...corsHeaders, "Content-Type": "application/json" } },
      );
    }

    // GET /payments/history — strictly scoped to authenticated user (no IDOR)
    if (req.method === "GET" && path === "history") {
      const { data: payments, error } = await supabaseClient
        .from("payments")
        .select("id, provider, plan, billing_cycle, amount, currency, status, created_at, webhook_received_at")
        .eq("user_id", user.id)
        .order("created_at", { ascending: false });

      if (error) {
        return new Response(JSON.stringify({ error: "Failed to fetch payments" }), {
          status: 500,
          headers: { ...corsHeaders, "Content-Type": "application/json" },
        });
      }

      return new Response(JSON.stringify({ payments }), {
        headers: { ...corsHeaders, "Content-Type": "application/json" },
      });
    }

    // POST /payments/verify — READ-ONLY status check; only signed provider webhooks may mark succeeded
    if (req.method === "POST" && path === "verify") {
      const body = await req.json();
      const { payment_id } = body;

      if (!payment_id || typeof payment_id !== "string") {
        return new Response(JSON.stringify({ error: "Invalid payment_id" }), {
          status: 400,
          headers: { ...corsHeaders, "Content-Type": "application/json" },
        });
      }

      const { data: payment, error } = await supabaseClient
        .from("payments")
        .select("id, plan, status, provider, webhook_received_at")
        .eq("id", payment_id)
        .eq("user_id", user.id)
        .single();

      if (error || !payment) {
        return new Response(JSON.stringify({ error: "Payment not found" }), {
          status: 404,
          headers: { ...corsHeaders, "Content-Type": "application/json" },
        });
      }

      if (payment.status !== "succeeded" || !payment.webhook_received_at) {
        return new Response(
          JSON.stringify({
            verified: false,
            status: payment.status,
            message: "Awaiting signed provider webhook confirmation.",
          }),
          { status: 409, headers: { ...corsHeaders, "Content-Type": "application/json" } },
        );
      }

      return new Response(JSON.stringify({ verified: true, payment }), {
        headers: { ...corsHeaders, "Content-Type": "application/json" },
      });
    }

    return new Response(JSON.stringify({ error: "Not found" }), {
      status: 404,
      headers: { ...corsHeaders, "Content-Type": "application/json" },
    });
  } catch (error) {
    console.error("Payments error:", error);
    return new Response(JSON.stringify({ error: "Internal server error" }), {
      status: 500,
      headers: { ...corsHeaders, "Content-Type": "application/json" },
    });
  }
});
