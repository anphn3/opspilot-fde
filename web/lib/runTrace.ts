"use client";

// Follows one run. The API streams every checkpoint as soon as its transaction has committed (server-sent events, see
// src/opspilot/api/events.py). EventSource cannot send an Authorization header, so the stream is read with fetch. When
// it cannot be read, the run is polled instead: the page shows the same checkpoints either way, only later.

import { useCallback, useEffect, useState } from "react";

import { useSession } from "./session";
import { ACTIVE_STATUSES, type RunStatus, type RunView, type StepView, type TraceView } from "./types";

/** The server sends the run right after it accepts a connection. Silence means that something in between buffers. */
const FIRST_EVENT_MS = 4_000;
const RECONNECT_MS = 500;
const POLL_ACTIVE_MS = 400;
const POLL_PAUSED_MS = 2_000;

export type Delivery = "stream" | "poll";

export interface FollowedRun {
  trace: TraceView | null;
  error: unknown;
  delivery: Delivery;
  retry: () => void;
}

interface ServerEvent {
  name: string;
  data: string;
}

/** The events of a text/event-stream body. Comments (heartbeats) and ids are dropped: a step carries its own number. */
async function* readEvents(body: ReadableStream<Uint8Array>): AsyncGenerator<ServerEvent> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return;
      buffer += decoder.decode(value, { stream: true });
      const blocks = buffer.split("\n\n");
      buffer = blocks.pop() ?? "";
      for (const block of blocks) {
        const fields = block.split("\n");
        const data = fields.filter((line) => line.startsWith("data: ")).map((line) => line.slice(6));
        const name = fields.find((line) => line.startsWith("event: "))?.slice(7);
        if (name) yield { name, data: data.join("\n") };
      }
    }
  } finally {
    void reader.cancel().catch(() => undefined);
  }
}

function isFinal(status: RunStatus): boolean {
  return !ACTIVE_STATUSES.has(status) && status !== "AWAITING_APPROVAL";
}

function withStep(trace: TraceView | null, step: StepView): TraceView | null {
  if (!trace) return trace;
  const others = trace.steps.filter((known) => known.seq !== step.seq);
  return { ...trace, steps: [...others, step].sort((a, b) => a.seq - b.seq) };
}

/** @param viewer changes when the run has to be read again with another persona's permissions. */
export function useRunTrace(runId: string | null, viewer = ""): FollowedRun {
  const { call, request } = useSession();
  const [trace, setTrace] = useState<TraceView | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [delivery, setDelivery] = useState<Delivery>("stream");
  const [attempt, setAttempt] = useState(0);

  useEffect(() => setTrace(null), [runId, viewer]);

  useEffect(() => {
    if (!runId) return;
    const stopped = new AbortController();
    const path = `/api/v1/runs/${runId}`;
    let lastSeq = 0;
    let streaming = true;
    setDelivery("stream");

    const load = async (): Promise<RunStatus> => {
      const next = await call<TraceView>(`${path}/trace`, { signal: stopped.signal });
      lastSeq = next.steps.at(-1)?.seq ?? 0;
      setTrace(next);
      setError(null);
      return next.run.status;
    };

    /** Reads one connection to its end. The server closes it when the run ends, or after a few minutes. */
    const stream = async (): Promise<void> => {
      const connection = new AbortController();
      const silence = setTimeout(() => connection.abort(), FIRST_EVENT_MS);
      try {
        const response = await request(`${path}/events`, {
          signal: AbortSignal.any([stopped.signal, connection.signal]),
          headers: { Accept: "text/event-stream", "Last-Event-ID": String(lastSeq) },
        });
        if (!response.body) throw new Error("the response has no body to stream");
        for await (const event of readEvents(response.body)) {
          clearTimeout(silence);
          if (stopped.signal.aborted || event.name === "end") return;
          if (event.name === "step") {
            const step = JSON.parse(event.data) as StepView;
            lastSeq = Math.max(lastSeq, step.seq);
            setTrace((current) => withStep(current, step));
          } else if (event.name === "run") {
            const run = JSON.parse(event.data) as RunView;
            setTrace((current) => (current ? { ...current, run } : current));
          }
        }
      } finally {
        clearTimeout(silence);
        connection.abort();
      }
    };

    const follow = async () => {
      let status = await load();
      while (!isFinal(status) && !stopped.signal.aborted) {
        if (streaming) {
          try {
            await stream();
          } catch {
            if (stopped.signal.aborted) return;
            streaming = false;
            setDelivery("poll");
          }
        }
        const wait = streaming ? RECONNECT_MS : status === "AWAITING_APPROVAL" ? POLL_PAUSED_MS : POLL_ACTIVE_MS;
        // The run's audit events are not part of the stream, so the trace is read once more when it ends.
        status = await load();
        if (!isFinal(status)) await new Promise((resolve) => setTimeout(resolve, wait));
      }
    };

    follow().catch((failure: unknown) => {
      if (!stopped.signal.aborted) setError(failure);
    });
    return () => stopped.abort();
  }, [runId, viewer, attempt, call, request]);

  const retry = useCallback(() => {
    setError(null);
    setAttempt((n) => n + 1);
  }, []);
  return { trace, error, delivery, retry };
}
