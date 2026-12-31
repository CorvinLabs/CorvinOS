/** Texts of the "tell a trusted person" settings and the incident list (en/de). */
import type { Lang } from "./child-safety-text";

export interface NotifyText {
  title: string; intro: string; enable: string; contactName: string; channel: string; address: string; detail: string;
  channels: Record<string, string>; details: Record<string, string>; triggers: Record<string, string>;
  repeatAfter: string; save: string; saved: string; notConnected: string; incidents: string; noIncidents: string;
  off: string; hits24: (n: number) => string; reason: Record<string, string>; kind: Record<string, string>;
  detailNote: string; language: string; langs: Record<string, string>; connected: (c: string) => string; connectHint: string;
  yes: string; no: string;
}

const EN: NotifyText = {
  title: "Tell a trusted person", intro: "Choose whether serious incidents are reported, who is told and how much they learn. Message text is never stored or sent.",
  enable: "Report incidents", contactName: "Who should be told (name)", channel: "How to reach them", address: "Address or number",
  detail: "How much to show",
  channels: { in_app: "Only in this parent area", email: "Email", telegram: "Telegram", discord: "Discord", whatsapp: "WhatsApp", slack: "Slack", signal: "Signal", teams: "Teams" },
  details: { type: "Only the kind of incident and when", details: "Also where it happened, the rule and how often it was blocked" },
  triggers: { self_harm: "Self-harm", grooming: "Grooming", repeated: "The same thing blocked again and again" },
  repeatAfter: "Report repeated blocks after", save: "Save notification settings", saved: "Saved.",
  notConnected: "This channel is not connected on this installation, so nothing can be sent through it. Incidents are still collected and shown in this parent area.",
  language: "Language of the message", langs: { en: "English", de: "Deutsch" },
  connected: (c) => `Messages go out through your ${c} bridge.`, connectHint: "Connect the bridge first (Bridges page), then choose it here.", yes: "connected", no: "not connected",
  incidents: "Reported incidents", noIncidents: "Nothing has been reported.", off: "Incident reports are switched off.",
  hits24: (n) => `Blocked ${n} time${n === 1 ? "" : "s"} in the last 24 hours`,
  reason: { self_harm: "Self-harm", grooming: "Grooming", repeated: "Blocked repeatedly" },
  kind: { prompt: "in a message", tool: "in an action", response: "in a reply" },
  detailNote: "More detail helps you decide on a release; less keeps more of the child's privacy.",
};

const DE: NotifyText = {
  title: "Vertrauensperson informieren", intro: "Legen Sie fest, ob ernste Vorfälle gemeldet werden, wer informiert wird und wie viel er erfährt. Nachrichtentext wird nie gespeichert oder gesendet.",
  enable: "Vorfälle melden", contactName: "Wer soll informiert werden (Name)", channel: "Wie ist die Person erreichbar", address: "Adresse oder Nummer",
  detail: "Wie viele Angaben zeigen",
  channels: { in_app: "Nur in diesem Elternbereich", email: "E-Mail", telegram: "Telegram", discord: "Discord", whatsapp: "WhatsApp", slack: "Slack", signal: "Signal", teams: "Teams" },
  details: { type: "Nur Art und Zeitpunkt des Vorfalls", details: "Zusätzlich wo es passierte, die Regel und wie oft es gesperrt wurde" },
  triggers: { self_harm: "Selbstverletzung", grooming: "Grooming", repeated: "Dasselbe wird immer wieder gesperrt" },
  repeatAfter: "Wiederholte Sperren melden ab", save: "Meldungs-Einstellungen speichern", saved: "Gespeichert.",
  notConnected: "Dieser Kanal ist auf dieser Installation nicht verbunden, daher kann darüber nichts gesendet werden. Vorfälle werden weiterhin gesammelt und in diesem Elternbereich angezeigt.",
  language: "Sprache der Nachricht", langs: { en: "English", de: "Deutsch" },
  connected: (c) => `Nachrichten gehen über Ihre ${c}-Brücke.`, connectHint: "Verbinden Sie zuerst die Brücke (Seite Brücken) und wählen Sie sie dann hier.", yes: "verbunden", no: "nicht verbunden",
  incidents: "Gemeldete Vorfälle", noIncidents: "Es wurde nichts gemeldet.", off: "Vorfallsmeldungen sind ausgeschaltet.",
  hits24: (n) => `${n}-mal in den letzten 24 Stunden gesperrt`,
  reason: { self_harm: "Selbstverletzung", grooming: "Grooming", repeated: "Wiederholt gesperrt" },
  kind: { prompt: "in einer Nachricht", tool: "bei einer Aktion", response: "in einer Antwort" },
  detailNote: "Mehr Angaben helfen bei der Entscheidung über eine Freigabe, weniger schont die Privatsphäre des Kindes.",
};

export const NOTIFY_TEXT: Record<Lang, NotifyText> = { en: EN, de: DE };
