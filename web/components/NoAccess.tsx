"use client";

import type { ReactNode } from "react";

import { phrase } from "@/lib/format";
import { useSession } from "@/lib/session";

import { Button, Notice, Section } from "./ui";

/** A page this persona may not open: why not, and who in the same tenant may. */
export function NoAccess({ to, children }: { to: string; children: ReactNode }) {
  const { session, tenant, signIn, signingIn } = useSession();
  if (!session) return null;
  const approvers = (tenant?.users ?? []).filter((user) => user.permissions.includes("approve"));
  return (
    <div className="max-w-2xl space-y-6">
      <Notice icon="lock" title={`${session.principal.display_name} (${phrase(session.principal.role)}) cannot see ${to}`}>
        {children}
      </Notice>
      {approvers.length > 0 && (
        <Section title="Switch to an approver">
          <div className="flex flex-wrap gap-2">
            {approvers.map((approver) => (
              <Button
                key={approver.user_id}
                disabled={signingIn}
                onClick={() => void signIn(session.tenantId, approver.user_id).catch(() => undefined)}
              >
                {approver.display_name} ({phrase(approver.role)})
              </Button>
            ))}
          </div>
        </Section>
      )}
    </div>
  );
}
