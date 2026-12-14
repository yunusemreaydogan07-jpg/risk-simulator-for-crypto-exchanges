"use client";

import { useState } from "react";
import { formatTimestampTr, noteKindLabelTr } from "@/lib/format";
import type { NoteDetail, NoteKind, NoteSummary } from "@/lib/types";
import { MarkdownView } from "./MarkdownView";

export interface AgentNotesPanelProps {
  notes: NoteSummary[];
  selectedNoteId: number | null;
  selectedNote: NoteDetail | null;
  noteLoading: boolean;
  noteError: string | null;
  onSelectNote: (noteId: number) => void;
  notesError?: string;
}

type KindFilter = "ALL" | NoteKind;

function summarizeToolOutput(output: unknown): string {
  if (output === null || output === undefined) return "—";
  if (typeof output === "string") return output.slice(0, 140);
  try {
    const json = JSON.stringify(output);
    return json.length > 220 ? `${json.slice(0, 220)}…` : json;
  } catch {
    return String(output);
  }
}

export function AgentNotesPanel({
  notes,
  selectedNoteId,
  selectedNote,
  noteLoading,
  noteError,
  onSelectNote,
  notesError,
}: AgentNotesPanelProps) {
  const [kindFilter, setKindFilter] = useState<KindFilter>("ALL");
  const [toolsExpanded, setToolsExpanded] = useState(false);

  const filteredNotes =
    kindFilter === "ALL"
      ? notes
      : notes.filter((n) => n.kind === kindFilter);

  const activeNote =
    selectedNote && selectedNote.note_id === selectedNoteId
      ? selectedNote
      : (notes.find((n) => n.note_id === selectedNoteId) ?? null);

  const toolCalls =
    selectedNote && selectedNote.note_id === selectedNoteId
      ? selectedNote.tool_calls
      : [];

  const unmatched = activeNote?.verification?.unmatched ?? [];
  const recErrors = activeNote?.verification?.recommendation_errors ?? [];

  return (
    <section className="panel" aria-labelledby="heading-agent-notes">
      <div className="panel-header">
        <div>
          <h2 id="heading-agent-notes" className="panel-title">
            AI Risk Agent Notları &amp; Denetim İzi
          </h2>
          <p className="panel-subtitle">
            Neden → Etki → Öneri notları, yönetim raporları ve senaryo önerileri ·
            Sayı doğrulaması zorunlu (ADR-0007)
          </p>
        </div>

        <div className="filter-group" role="group" aria-label="Not türü filtresi">
          {(
            [
              ["ALL", "Tümü"],
              ["breach_note", "İhlal Notu"],
              ["board_report", "Yönetim Raporu"],
              ["scenario_suggestion", "Senaryo Önerisi"],
            ] as const
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              className={
                kindFilter === id
                  ? "filter-btn filter-btn-active"
                  : "filter-btn"
              }
              onClick={() => setKindFilter(id)}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      {notesError && notes.length === 0 ? (
        <div className="empty-state">
          AI notları şu an alınamıyor:{" "}
          <span className="mono">{notesError}</span>
        </div>
      ) : notes.length === 0 ? (
        <div className="empty-state">
          Henüz AI Risk Agent tarafından oluşturulmuş not bulunmuyor. Kırmızı
          limit ihlali veya rapor çalıştırması sonrasında burada listelenir.
        </div>
      ) : (
        <div className="notes-split">
          <div className="notes-list" role="listbox" aria-label="Agent not listesi">
            {filteredNotes.length === 0 ? (
              <div className="empty-state">
                Seçili türde not bulunmuyor.
              </div>
            ) : (
              filteredNotes.map((note) => {
                const isSelected = note.note_id === selectedNoteId;
                return (
                  <button
                    key={note.note_id}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    className={
                      isSelected
                        ? "note-list-item note-list-item-active"
                        : "note-list-item"
                    }
                    onClick={() => onSelectNote(note.note_id)}
                  >
                    <div className="note-item-top">
                      <span className="badge badge-neutral">
                        {noteKindLabelTr(note.kind)}
                      </span>
                      <span
                        className={
                          note.verification_passed
                            ? "badge badge-green"
                            : "badge badge-red"
                        }
                      >
                        {note.verification_passed
                          ? "Doğrulandı"
                          : "Doğrulama Başarısız"}
                      </span>
                    </div>
                    <div className="note-item-subject mono">
                      {note.limit_id ?? note.subject_key}
                    </div>
                    <div className="note-item-meta mono">
                      <span>{formatTimestampTr(note.as_of)}</span>
                      <span>·</span>
                      <span>{note.model}</span>
                      {note.tool_call_count !== undefined && (
                        <>
                          <span>·</span>
                          <span>{note.tool_call_count} araç</span>
                        </>
                      )}
                    </div>
                  </button>
                );
              })
            )}
          </div>

          <div className="note-detail-pane">
            {noteLoading && !activeNote ? (
              <div className="empty-state">Not detayı yükleniyor…</div>
            ) : noteError && !activeNote ? (
              <div className="callout callout-danger">{noteError}</div>
            ) : !activeNote ? (
              <div className="empty-state">
                İncelemek için soldan bir not seçin.
              </div>
            ) : (
              <>
                <div className="note-meta-bar">
                  <div className="meta-chip">
                    <span className="meta-chip-label">Tür</span>
                    <span>{noteKindLabelTr(activeNote.kind)}</span>
                  </div>
                  <div className="meta-chip">
                    <span className="meta-chip-label">Model</span>
                    <span className="mono">{activeNote.model}</span>
                  </div>
                  <div className="meta-chip">
                    <span className="meta-chip-label">Deneme</span>
                    <span className="mono">{activeNote.attempts}</span>
                  </div>
                  <div className="meta-chip">
                    <span className="meta-chip-label">as_of</span>
                    <span className="mono">
                      {formatTimestampTr(activeNote.as_of)}
                    </span>
                  </div>
                  <div className="meta-chip">
                    <span className="meta-chip-label">Fiyat Snapshot</span>
                    <span className="mono">
                      {activeNote.price_snapshot_id !== null
                        ? `#${activeNote.price_snapshot_id}`
                        : "—"}
                    </span>
                  </div>
                  <div className="meta-chip">
                    <span className="meta-chip-label">Sayı Doğrulama</span>
                    <span
                      className={
                        activeNote.verification_passed
                          ? "badge badge-green"
                          : "badge badge-red"
                      }
                    >
                      {activeNote.verification_passed
                        ? "Doğrulandı"
                        : "Doğrulama Başarısız"}
                    </span>
                  </div>
                </div>

                {(!activeNote.verification_passed ||
                  unmatched.length > 0 ||
                  recErrors.length > 0) && (
                  <div className="callout callout-danger">
                    <strong>Sayı / Öneri Doğrulama Detayı:</strong>{" "}
                    {unmatched.length > 0 && (
                      <span>
                        Eşleşmeyen sayılar:{" "}
                        <span className="mono">{unmatched.join(", ")}</span>.{" "}
                      </span>
                    )}
                    {recErrors.length > 0 && (
                      <span>
                        Öneri hataları:{" "}
                        <span className="mono">{recErrors.join("; ")}</span>.
                      </span>
                    )}
                    {unmatched.length === 0 && recErrors.length === 0 && (
                      <span>Doğrulama başarısız olarak işaretlendi.</span>
                    )}
                  </div>
                )}

                <div className="note-markdown-body">
                  <MarkdownView markdown={activeNote.note_markdown} />
                </div>

                <div className="tool-drawer">
                  <button
                    type="button"
                    id="btn-toggle-tool-calls"
                    className="tool-drawer-toggle"
                    aria-expanded={toolsExpanded}
                    onClick={() => setToolsExpanded((v) => !v)}
                  >
                    <span>
                      Salt-Okunur Araç Çağrıları ({toolCalls.length})
                    </span>
                    <span className="mono">
                      {toolsExpanded ? "Gizle ▲" : "Göster ▼"}
                    </span>
                  </button>

                  {toolsExpanded && (
                    <div className="tool-drawer-body">
                      <div className="callout callout-info">
                        <strong>ADR-0007 Güvenlik Sınırı:</strong> LLM&rsquo;in
                        yazma, onay veya transfer yetkisi yoktur. Yalnızca
                        aşağıdaki salt-okunur araçları (<span className="mono">GET</span>)
                        çağırabilir; notu kaydeden sistem kodudur.
                      </div>

                      {noteLoading ? (
                        <div className="empty-state">
                          Araç çağrı günlüğü yükleniyor…
                        </div>
                      ) : toolCalls.length === 0 ? (
                        <div className="empty-state">
                          Bu not için kaydedilmiş araç çağrısı yok.
                        </div>
                      ) : (
                        <div className="tool-call-list">
                          {toolCalls.map((call, idx) => (
                            <div
                              key={`${call.tool_use_id ?? call.name}-${idx}`}
                              className="tool-call-item"
                            >
                              <div className="tool-call-head">
                                <span className="mono tool-name">
                                  {call.name}
                                </span>
                                <span className="cell-sub mono">
                                  {call.attempt ? `deneme #${call.attempt} · ` : ""}
                                  {call.turn ? `tur #${call.turn}` : ""}
                                </span>
                                {call.is_error && (
                                  <span className="badge badge-red">HATA</span>
                                )}
                              </div>
                              <div className="tool-call-io">
                                <div>
                                  <span className="kv-label">Girdi: </span>
                                  <code className="md-inline-code mono">
                                    {JSON.stringify(call.input)}
                                  </code>
                                </div>
                                <div className="tool-call-out mono">
                                  <span className="kv-label">Çıktı: </span>
                                  {call.is_error
                                    ? (call.error ?? "Hata")
                                    : summarizeToolOutput(call.output)}
                                </div>
                              </div>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              </>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
