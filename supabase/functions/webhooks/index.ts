import { serve } from "https://deno.land/std@0.168.0/http/server.ts";
import { createClient } from "https://esm.sh/@supabase/supabase-js@2";
import { SECURITY_HEADERS, timingSafeEqual } from "../_shared/cors.ts";

const jsonHeaders: Record<string, string> = {
  ...SECURITY_HEADERS,
  "Content-Type": "application/json",
};

// Crypto utilities for constant-time webhook signature verification
async function verifyStripeSignature(
  payload: string,
  signature: string,
  secret: string,
): Promise<boolean> {
  if (!secret || !signature) return false;

  try {
    const parts = signature.split(",").map((p) => p.trim());
    const timestamp = parts.find((p) => p.startsWith("t="))?.slice(2);
    const v1Signatures = parts
      .filter((p) => p.startsWith("v1="))
      .map((p) => p.slice(3))
      .filter(Boolean);

    if (!timestamp || v1Signatures.length === 0) return false;

    const timestampNum = Number(timestamp);
    if (!Number.isFinite(timestampNum) || !Number.isInteger(timestampNum)) return false;

    // Replay window: 5 minutes
    const now = Math.floor(Date.now() / 1000);
    if (Math.abs(now - timestampNum) > 300) return false;

    const signedPayload = `${timestamp}.${payload}`;
    const encoder = new TextEncoder();
    const key = await crypto.subtle.importKey(
      "raw",
      encoder.encode(secret),
      { name: "HMAC", hash: "SHA-256" },
      false,
      ["sign"],
    );
    const signatureBytes = await crypto.subtle.sign("HMAC", key, encoder.encode(signedPayload));
    const expectedSignature = Array.from(new Uint8Array(signatureBytes))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");

    // Support multiple v1 signatures during Stripe secret rotation
    let matched = false;
    for (const candidate of v1Signatures) {
      if (timingSafeEqual(expectedSignature, candidate.toLowerCase())) {
        matched = true;
      }
    }
    return matched;
  } catch {
    return false;
  }
}

async function verifyRazorpaySignature(
  payload: string,
  signature: string,
  secret: string,
): Promise<boolean> {
  if (!secret || !signature) return false;

  try {
    const encoder = new TextEncoder();
    const key = await crypto.subtle.importKey(
      "raw",
      encoder.encode(secret),
      { name: "HMAC", hash: "SHA-256" },
      false,
      ["sign"],
    );
    const signatureBytes = await crypto.subtle.sign("HMAC", key, encoder.encode(payload));
    const expectedSignature = Array.from(new Uint8Array(signatureBytes))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");

    return timingSafeEqual(expectedSignature, signature.toLowerCase());
  } catch {
    return false;
  }
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
async function isEventProcessed(supabase: any, eventId: string): Promise<boolean> {
  const { data } = await supabase
    .from("payment_webhook_events")
    .select("id")
    .eq("event_id", eventId)
    .eq("processed", true)
    .single();
  return !!data;
}

serve(async (req) => {
  // Server-to-server webhook endpoint: only POST is allowed
  if (req.method !== "POST") {
    return new Response(JSON.stringify({ error: "Method not allowed" }), {
      status: 405,
      headers: jsonHeaders,
    });
  }

  const supabaseClient = createClient(
    Deno.env.get("SUPABASE_URL") ?? "",
    Deno.env.get("SUPABASE_SERVICE_ROLE_KEY") ?? "",
  );

  try {
    const url = new URL(req.url);
    const provider = url.pathname.split("/").pop();
    if (provider !== "stripe" && provider !== "razorpay") {
      return new Response(JSON.stringify({ error: "Unsupported webhook provider" }), {
        status: 400,
        headers: jsonHeaders,
      });
    }

    const body = await req.text();
    const stripeSignature = req.headers.get("stripe-signature") || "";
    const razorpaySignature = req.headers.get("x-razorpay-signature") || "";

    const stripeWebhookSecret = Deno.env.get("STRIPE_WEBHOOK_SECRET") || "";
    const razorpayWebhookSecret = Deno.env.get("RAZORPAY_WEBHOOK_SECRET") || "";

    // FAIL-CLOSED: webhook secret MUST be configured and signature MUST verify
    let signatureVerified = false;
    if (provider === "stripe") {
      if (!stripeWebhookSecret) {
        console.error("STRIPE_WEBHOOK_SECRET is not configured — rejecting webhook");
        return new Response(JSON.stringify({ error: "Webhook verification not configured" }), {
          status: 500,
          headers: jsonHeaders,
        });
      }
      signatureVerified = await verifyStripeSignature(body, stripeSignature, stripeWebhookSecret);
    } else {
      if (!razorpayWebhookSecret) {
        console.error("RAZORPAY_WEBHOOK_SECRET is not configured — rejecting webhook");
        return new Response(JSON.stringify({ error: "Webhook verification not configured" }), {
          status: 500,
          headers: jsonHeaders,
        });
      }
      signatureVerified = await verifyRazorpaySignature(
        body,
        razorpaySignature,
        razorpayWebhookSecret,
      );
    }

    if (!signatureVerified) {
      console.error(`${provider} signature verification failed`);
      await supabaseClient.from("security_audit_log").insert({
        event_type: "webhook_signature_failure",
        actor_id: null,
        resource_type: "payment_webhook",
        resource_id: null,
        action: `${provider}_webhook_rejected`,
        outcome: "denied",
        metadata: { reason: "invalid_signature", provider },
      });
      return new Response(JSON.stringify({ error: "Invalid signature" }), {
        status: 401,
        headers: jsonHeaders,
      });
    }

    // Parse payload strictly after signature verification
    let payload: Record<string, unknown>;
    try {
      payload = JSON.parse(body);
    } catch {
      return new Response(JSON.stringify({ error: "Invalid JSON" }), {
        status: 400,
        headers: jsonHeaders,
      });
    }

    const eventType = (payload.type as string) || (payload.event as string) || "";
    if (!eventType) {
      return new Response(JSON.stringify({ error: "Missing event type" }), {
        status: 400,
        headers: jsonHeaders,
      });
    }

    const eventId = (payload.id as string) || "";
    if (!eventId) {
      return new Response(JSON.stringify({ error: "Missing event id" }), {
        status: 400,
        headers: jsonHeaders,
      });
    }

    if (await isEventProcessed(supabaseClient, eventId)) {
      return new Response(JSON.stringify({ received: true, duplicate: true }), {
        headers: jsonHeaders,
      });
    }

    const { error: logError } = await supabaseClient.from("payment_webhook_events").insert({
      provider,
      event_type: eventType,
      event_id: eventId,
      payload,
      signature_verified: true,
      processed: false,
    });
    if (logError) {
      console.error("Failed to log webhook event:", logError);
    }

    let paymentId: string | null = null;
    let newStatus: string | null = null;
    let userId: string | null = null;
    let plan: string | null = null;

    if (provider === "stripe") {
      const data = payload.data as Record<string, unknown> | undefined;
      const object = data?.object as Record<string, unknown> | undefined;
      const metadata = object?.metadata as Record<string, string> | undefined;
      paymentId = metadata?.payment_id || null;

      if (eventType === "payment_intent.succeeded" && paymentId) {
        newStatus = "succeeded";
        await supabaseClient
          .from("payments")
          .update({
            status: newStatus,
            provider_payment_id: object?.id as string,
            webhook_received_at: new Date().toISOString(),
          })
          .eq("id", paymentId)
          .eq("provider", "stripe");

        const { data: payment } = await supabaseClient
          .from("payments")
          .select("user_id, plan")
          .eq("id", paymentId)
          .single();

        if (payment) {
          userId = payment.user_id;
          plan = payment.plan;
          await supabaseClient.from("billing_subscriptions").upsert(
            {
              user_id: payment.user_id,
              plan: payment.plan,
              status: "active",
              renewed_at: new Date().toISOString(),
            },
            { onConflict: "user_id" },
          );
        }
      } else if (eventType === "payment_intent.payment_failed" && paymentId) {
        newStatus = "failed";
        await supabaseClient
          .from("payments")
          .update({ status: newStatus, webhook_received_at: new Date().toISOString() })
          .eq("id", paymentId)
          .eq("provider", "stripe");
      } else if (eventType === "charge.refunded" && paymentId) {
        newStatus = "refunded";
        await supabaseClient
          .from("payments")
          .update({ status: newStatus, webhook_received_at: new Date().toISOString() })
          .eq("id", paymentId)
          .eq("provider", "stripe");
      }
    } else {
      const payloadData = payload.payload as Record<string, unknown> | undefined;
      const payment = payloadData?.payment as Record<string, unknown> | undefined;
      const entity = payment?.entity as Record<string, unknown> | undefined;
      const notes = entity?.notes as Record<string, string> | undefined;
      paymentId = notes?.payment_id || null;

      if (eventType === "payment.captured" && paymentId) {
        newStatus = "succeeded";
        await supabaseClient
          .from("payments")
          .update({
            status: newStatus,
            provider_payment_id: entity?.id as string,
            webhook_received_at: new Date().toISOString(),
          })
          .eq("id", paymentId)
          .eq("provider", "razorpay");

        const { data: paymentRecord } = await supabaseClient
          .from("payments")
          .select("user_id, plan")
          .eq("id", paymentId)
          .single();

        if (paymentRecord) {
          userId = paymentRecord.user_id;
          plan = paymentRecord.plan;
          await supabaseClient.from("billing_subscriptions").upsert(
            {
              user_id: paymentRecord.user_id,
              plan: paymentRecord.plan,
              status: "active",
              renewed_at: new Date().toISOString(),
            },
            { onConflict: "user_id" },
          );
        }
      } else if (eventType === "payment.failed" && paymentId) {
        newStatus = "failed";
        await supabaseClient
          .from("payments")
          .update({ status: newStatus, webhook_received_at: new Date().toISOString() })
          .eq("id", paymentId)
          .eq("provider", "razorpay");
      } else if (eventType === "refund.processed" && paymentId) {
        newStatus = "refunded";
        await supabaseClient
          .from("payments")
          .update({ status: newStatus, webhook_received_at: new Date().toISOString() })
          .eq("id", paymentId)
          .eq("provider", "razorpay");
      }
    }

    await supabaseClient
      .from("payment_webhook_events")
      .update({ processed: true, processed_at: new Date().toISOString() })
      .eq("event_id", eventId);

    if (paymentId && newStatus) {
      await supabaseClient.from("security_audit_log").insert({
        event_type: "payment_state_change",
        actor_id: userId,
        resource_type: "payment",
        resource_id: paymentId,
        action: `${provider}_${eventType}`,
        outcome: "success",
        metadata: {
          new_status: newStatus,
          plan,
          signature_verified: true,
          signature_required: true,
        },
      });
    }

    return new Response(JSON.stringify({ received: true }), { headers: jsonHeaders });
  } catch (error) {
    console.error("Webhook error:", error);
    return new Response(JSON.stringify({ error: "An internal error occurred" }), {
      status: 500,
      headers: jsonHeaders,
    });
  }
});
