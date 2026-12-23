"use client";

import { useRef, useState } from "react";

import { dateTime } from "@/lib/format";
import { displayName, useSession } from "@/lib/session";
import type { PacketVerdict, RunView } from "@/lib/types";

import { Icon, Spinner, type IconName } from "./Icon";
import { Button, ErrorNotice, Mono, Notice, Section, type Tone } from "./ui";

type Format = "markdown" | "json";

const VERDICT: Record<PacketVerdict["status"], { tone: Tone; icon: IconName; title: string }> = {
  authentic: { tone: "good", icon: "checkCircle", title: "Authentic: this is the file the platform issued" },
  altered: { tone: "critical", icon: "octagon", title: "Altered: this file is not what the platform issued" },
  not_issued: { tone: "attention", icon: "triangle", title: "Not issued by this platform" },
};

/** Hands the browser a file it has no URL for, because the request needs the persona's token. */
function save(content: Blob, name: string): void {
  const url = URL.createObjectURL(content);
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  link.click();
  URL.revokeObjectURL(url);
}

/** Issue a run's audit packet, and check any packet against what was issued. */
export function AuditPacket({ run }: { run: RunView }) {
  const { request, call, catalog } = useSession();
  const file = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState<Format | "check" | null>(null);
  const [issued, setIssued] = useState<{ name: string; checksum: string } | null>(null);
  const [verdict, setVerdict] = useState<PacketVerdict | null>(null);
  const [error, setError] = useState<unknown>(null);

  async function issue(format: Format) {
    setBusy(format);
    setError(null);
    setVerdict(null);
    try {
      const response = await request(`/api/v1/runs/${run.id}/audit-packet?format=${format}`, { headers: { Accept: "*/*" } });
      const name = /filename="([^"]+)"/.exec(response.headers.get("Content-Disposition") ?? "")?.[1] ?? `audit-packet-${run.id}`;
      save(await response.blob(), name);
      setIssued({ name, checksum: response.headers.get("X-Packet-Checksum") ?? "" });
    } catch (failure) {
      setError(failure);
    } finally {
      setBusy(null);
    }
  }

  async function check(chosen: File) {
    setBusy("check");
    setError(null);
    setIssued(null);
    setVerdict(null);
    try {
      const result = await call<PacketVerdict>("/api/v1/audit-packets/verify", { body: { document: await chosen.text() } });
      setVerdict(result);
    } catch (failure) {
      setError(failure);
    } finally {
      setBusy(null);
    }
  }

  const style = verdict && VERDICT[verdict.status];
  return (
    <Section
      title="Audit packet"
      headingId="audit-packet"
      meta="The whole run as one file: who asked, what they could see, which rules applied, who approved, what was executed. It carries a SHA-256 checksum, and issuing one is itself logged."
    >
      <div className="flex flex-wrap items-center gap-2">
        <Button onClick={() => void issue("markdown")} disabled={busy !== null}>
          {busy === "markdown" ? <Spinner size={13} /> : <Icon name="download" size={13} />} Markdown
        </Button>
        <Button onClick={() => void issue("json")} disabled={busy !== null}>
          {busy === "json" ? <Spinner size={13} /> : <Icon name="download" size={13} />} JSON
        </Button>
        <Button variant="ghost" onClick={() => file.current?.click()} disabled={busy !== null}>
          {busy === "check" ? <Spinner size={13} /> : <Icon name="shieldCheck" size={13} />} Check a packet
        </Button>
        <input
          ref={file}
          type="file"
          accept=".md,.json,.txt"
          className="sr-only"
          aria-label="Audit packet to check"
          tabIndex={-1}
          onChange={(event) => {
            const chosen = event.target.files?.[0];
            event.target.value = ""; // the same file can be checked again after it was edited
            if (chosen) void check(chosen);
          }}
        />
      </div>
      <div className="mt-3 space-y-3" aria-live="polite">
        {error !== null && <ErrorNotice error={error} />}
        {issued && (
          <p className="text-meta text-ink-2">
            Saved <Mono className="break-all text-ink">{issued.name}</Mono>, checksum <Mono className="break-all text-ink">{issued.checksum}</Mono>
          </p>
        )}
        {verdict && style && (
          <Notice tone={style.tone} icon={style.icon} title={style.title}>
            {verdict.detail}{" "}
            {verdict.issued_at && `Issued ${dateTime(verdict.issued_at)} by ${displayName(catalog, run.tenant_id, verdict.issued_by)}.`}
          </Notice>
        )}
      </div>
    </Section>
  );
}
