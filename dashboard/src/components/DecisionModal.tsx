"use client";

import { useEffect, useRef, useState } from "react";
import { ApiError } from "@/lib/api";
import { actionTypeLabelTr, formatTimestampTr } from "@/lib/format";
import type { ActionRecord, DecisionRequest } from "@/lib/types";

export interface DecisionModalProps {
  action: ActionRecord | null;
  onClose: () => void;
  onSubmit: (
    actionRequestId: number,
    payload: DecisionRequest,
  ) => Promise<void>;
}

export function DecisionModal({
  action,
  onClose,
  onSubmit,
}: DecisionModalProps) {
  const [decision, setDecision] = useState<"approve" | "reject">("approve");
  const [decidedBy, setDecidedBy] = useState("cro@demoborsa.tr");
  const [reason, setReason] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const reasonInputRef = useRef<HTMLTextAreaElement | null>(null);

  useEffect(() => {
    if (!action) return;
    const handleKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape" && !submitting) {
        onClose();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    const timer = setTimeout(() => {
      reasonInputRef.current?.focus();
    }, 30);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
      clearTimeout(timer);
    };
  }, [action, onClose, submitting]);

  if (!action) return null;

  const handleSubmit = async (ev: React.FormEvent) => {
    ev.preventDefault();
    const cleanDecidedBy = decidedBy.trim();
    const cleanReason = reason.trim();
    if (!cleanDecidedBy) {
      setErrorMsg("Karar veren (decided_by) alanı zorunludur.");
      return;
    }
    if (!cleanReason) {
      setErrorMsg("Gerekçe (reason) alanı boş bırakılamaz (FR-6.4).");
      return;
    }

    setSubmitting(true);
    setErrorMsg(null);
    try {
      await onSubmit(action.action_request_id, {
        decision,
        decided_by: cleanDecidedBy,
        reason: cleanReason,
      });
    } catch (err) {
      if (err instanceof ApiError) {
        setErrorMsg(`HTTP ${err.status}: ${err.message}`);
      } else if (err instanceof Error) {
        setErrorMsg(err.message);
      } else {
        setErrorMsg("Karar gönderilirken beklenmeyen bir hata oluştu.");
      }
      setSubmitting(false);
    }
  };

  const modalTitleId = `decision-modal-title-${action.action_request_id}`;
  const decidedById = `decision-decided-by-${action.action_request_id}`;
  const reasonId = `decision-reason-${action.action_request_id}`;

  return (
    <div
      className="modal-backdrop"
      role="presentation"
      onClick={(ev) => {
        if (ev.target === ev.currentTarget && !submitting) {
          onClose();
        }
      }}
    >
      <div
        className="modal-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby={modalTitleId}
      >
        <div className="modal-header">
          <div>
            <h2 id={modalTitleId} className="modal-title">
              İnsan Onayı Kararı —{" "}
              <span className="mono">#{action.action_request_id}</span>
            </h2>
            <p className="modal-subtitle">
              Limit: <span className="mono">{action.limit_id}</span> · Sorumlu:{" "}
              {action.owner}
            </p>
          </div>
          <button
            type="button"
            className="btn-icon"
            onClick={onClose}
            disabled={submitting}
            aria-label="Kapat"
          >
            ✕
          </button>
        </div>

        <div className="modal-summary">
          <div className="modal-kv">
            <span className="kv-label">Aksiyon Türü</span>
            <span className="kv-val">
              {actionTypeLabelTr(action.action_type)} (
              <span className="mono">{action.action_type}</span>)
            </span>
          </div>
          {action.target && (
            <div className="modal-kv">
              <span className="kv-label">Hedef Hesap</span>
              <span className="kv-val mono">{action.target}</span>
            </div>
          )}
          <div className="modal-kv">
            <span className="kv-label">İhlal Anı (as_of)</span>
            <span className="kv-val mono">
              {formatTimestampTr(action.as_of)}
            </span>
          </div>
          <div className="modal-kv">
            <span className="kv-label">Öneri Mesajı</span>
            <span className="kv-val">{action.message}</span>
          </div>
        </div>

        <div className="callout callout-warning">
          <strong>ADR-0004 Sınır Uyarısı:</strong> İnsan onayı yalnızca denetim
          kaydını (<span className="mono">action_requests</span> ve{" "}
          <span className="mono">approvals</span> akışı) günceller; sistem
          otomatik para transferi veya çekim dondurma icra etmez.
        </div>

        <form onSubmit={handleSubmit} className="modal-form">
          <fieldset className="form-fieldset">
            <legend className="form-label">Karar Seçimi</legend>
            <div className="decision-toggle">
              <label
                htmlFor={`decision-opt-approve-${action.action_request_id}`}
                className={
                  decision === "approve"
                    ? "toggle-option toggle-approve-active"
                    : "toggle-option"
                }
              >
                <input
                  id={`decision-opt-approve-${action.action_request_id}`}
                  type="radio"
                  name="decision"
                  value="approve"
                  checked={decision === "approve"}
                  onChange={() => setDecision("approve")}
                  disabled={submitting}
                />
                <span>Onayla (approve)</span>
              </label>
              <label
                htmlFor={`decision-opt-reject-${action.action_request_id}`}
                className={
                  decision === "reject"
                    ? "toggle-option toggle-reject-active"
                    : "toggle-option"
                }
              >
                <input
                  id={`decision-opt-reject-${action.action_request_id}`}
                  type="radio"
                  name="decision"
                  value="reject"
                  checked={decision === "reject"}
                  onChange={() => setDecision("reject")}
                  disabled={submitting}
                />
                <span>Reddet (reject)</span>
              </label>
            </div>
          </fieldset>

          <div className="form-group">
            <label htmlFor={decidedById} className="form-label">
              Karar Veren (<span className="mono">decided_by</span>) *
            </label>
            <input
              id={decidedById}
              type="text"
              className="form-input mono"
              value={decidedBy}
              onChange={(ev) => setDecidedBy(ev.target.value)}
              placeholder="cro@demoborsa.tr"
              required
              disabled={submitting}
            />
          </div>

          <div className="form-group">
            <label htmlFor={reasonId} className="form-label">
              Karar Gerekçesi (<span className="mono">reason</span>) *
            </label>
            <textarea
              ref={reasonInputRef}
              id={reasonId}
              className="form-textarea"
              rows={3}
              value={reason}
              onChange={(ev) => setReason(ev.target.value)}
              placeholder="Onay veya ret kararının operasyonel gerekçesini yazın…"
              required
              disabled={submitting}
            />
          </div>

          {errorMsg && (
            <div className="callout callout-danger" role="alert">
              {errorMsg}
            </div>
          )}

          <div className="modal-actions">
            <button
              type="button"
              className="btn btn-secondary"
              onClick={onClose}
              disabled={submitting}
            >
              Vazgeç
            </button>
            <button
              type="submit"
              className={
                decision === "approve" ? "btn btn-primary" : "btn btn-danger"
              }
              disabled={submitting || !reason.trim() || !decidedBy.trim()}
            >
              {submitting
                ? "Kaydediliyor…"
                : decision === "approve"
                  ? "Onayı Kaydet"
                  : "Reddi Kaydet"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
