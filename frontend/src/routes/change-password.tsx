import { useQueryClient } from "@tanstack/react-query";
import { createFileRoute, useNavigate } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { useChangePasswordEndpointApiV1AuthChangePasswordPost } from "@/api/generated/auth/auth";
import { useGetStatusApiV1SystemStatusGet } from "@/api/generated/system/system";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { AuthShell } from "@/components/AuthShell";
import { PasswordInput } from "@/components/PasswordInput";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { validateAuthRedirectSearch } from "@/lib/authGate";

/**
 * Forced change-password step for an initial-mode session (sticker password
 * not yet replaced). Unskippable: this and `POST /auth/logout` are the only
 * authenticated endpoints reachable in that mode server-side (see
 * `require_full_session` in palmimo_portal/deps.py).
 */
export const Route = createFileRoute("/change-password")({
  validateSearch: validateAuthRedirectSearch,
  component: ChangePasswordScreen,
});

function ChangePasswordScreen() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { redirect } = Route.useSearch();
  const queryClient = useQueryClient();
  const { data: status } = useGetStatusApiV1SystemStatusGet();
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [mismatch, setMismatch] = useState(false);
  const mutation = useChangePasswordEndpointApiV1AuthChangePasswordPost();

  function handleSubmit(event: React.FormEvent) {
    event.preventDefault();
    if (newPassword !== confirmPassword) {
      setMismatch(true);
      return;
    }
    setMismatch(false);
    mutation.mutate(
      { data: { new_password: newPassword } },
      {
        onSuccess: () => {
          // No screen reachable after this point may keep rendering the
          // pre-change auth state (auth_state === "initial") from cache.
          queryClient.clear();
          const connected = status?.state === "connected";
          if (connected && redirect) void navigate({ href: redirect, replace: true });
          else void navigate({ to: connected ? "/home" : "/wifi" });
        },
      },
    );
  }

  return (
    <AuthShell title={t("changePassword.title")} description={t("changePassword.body")}>
      <form className="flex flex-col gap-4" onSubmit={handleSubmit}>
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="new-password">{t("changePassword.newPasswordLabel")}</Label>
          <PasswordInput
            id="new-password"
            autoComplete="new-password"
            placeholder={t("changePassword.newPasswordPlaceholder")}
            required
            value={newPassword}
            onChange={(event) => setNewPassword(event.target.value)}
          />
        </div>
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="confirm-new-password">{t("changePassword.confirmPasswordLabel")}</Label>
          <PasswordInput
            id="confirm-new-password"
            autoComplete="new-password"
            required
            value={confirmPassword}
            onChange={(event) => setConfirmPassword(event.target.value)}
          />
        </div>
        {mismatch ? <p className="text-sm text-destructive">{t("changePassword.passwordMismatch")}</p> : null}
        <ApiErrorAlert error={mutation.error} />
        <Button type="submit" className="w-full" disabled={mutation.isPending}>
          {t("changePassword.submit")}
        </Button>
      </form>
    </AuthShell>
  );
}
