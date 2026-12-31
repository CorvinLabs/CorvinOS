/** Texts of the "tell a trusted person" settings and the incident list (en/de). */
import type { Lang } from "./child-safety-text";

export interface NotifyText {
  title: string; intro: string; enable: string; contactName: string; channel: string; address: string; detail: string;
  channels: Record<string, string>; details: Record<string, string>; triggers: Record<string, string>;
  repeatAfter: string; save: string; saved: string; notConnected: string; incidents: string; noIncidents: string;
  off: string; hits24: (n: number) => string; reason: Record<string, string>; kind: Record<string, string>;
  detailNote: string; language: string; langs: Record<string, string>; connected: (c: string) => string; connectHint: string;
  yes: string; no: string; helpButton: string; helpHide: string; helpTitle: string; help: Record<string, string[]>;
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
  helpButton: "Where do I find this?", helpHide: "Hide help", helpTitle: "How to find the address for this channel",
  help: {
    email: ["Enter the email address that should receive the notice.", "The email bridge must be connected so this installation can send mail."],
    telegram: ["Open Telegram and send any message to the bot @userinfobot. It replies with your numeric ID - enter that number.", "Then send your own Corvin bot one message (or press Start). A Telegram bot cannot write to you before you have written to it."],
    discord: ["In Discord open Settings, then Advanced, and switch on Developer Mode.", "Right-click the channel (or your private chat with the bot) where the notice should appear and choose Copy Channel ID. Enter that long number.", "The bot must be allowed to write in that channel."],
    whatsapp: ["Enter your phone number with the country code, digits only (for example 4915112345678).", "The chat must be enabled in the WhatsApp bridge, otherwise the bridge drops the message. Write to the bridge from that number once first."],
    slack: ["In Slack open the channel (or your direct message with the app) and open its details.", "At the bottom you find the Channel ID. It starts with C for a channel or D for a direct message. Enter it here."],
    signal: ["Enter your phone number in international format with a plus sign (for example +4915112345678).", "Write to the Signal bridge from that number once first."],
    teams: ["Enter the conversation ID of the chat the Teams bridge should write to, as shown in the bridge settings.", "If you are unsure, ask the person who set up the Teams bridge."],
  },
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
  helpButton: "Wo finde ich das?", helpHide: "Hilfe ausblenden", helpTitle: "So finden Sie die Adresse für diesen Kanal",
  help: {
    email: ["Tragen Sie die E-Mail-Adresse ein, die die Meldung bekommen soll.", "Die E-Mail-Brücke muss verbunden sein, damit diese Installation Mails senden kann."],
    telegram: ["Öffnen Sie Telegram und schreiben Sie dem Bot @userinfobot irgendeine Nachricht. Er antwortet mit Ihrer numerischen ID - tragen Sie diese Zahl ein.", "Schreiben Sie danach Ihrem eigenen Corvin-Bot einmal (oder drücken Sie Start). Ein Telegram-Bot kann Ihnen nicht schreiben, bevor Sie ihm geschrieben haben."],
    discord: ["Öffnen Sie in Discord die Einstellungen, dann Erweitert, und schalten Sie den Entwicklermodus ein.", "Klicken Sie mit der rechten Maustaste auf den Kanal (oder Ihren privaten Chat mit dem Bot), in dem die Meldung erscheinen soll, und wählen Sie Kanal-ID kopieren. Tragen Sie diese lange Zahl ein.", "Der Bot muss in diesem Kanal schreiben dürfen."],
    whatsapp: ["Tragen Sie Ihre Telefonnummer mit Ländervorwahl ein, nur Ziffern (zum Beispiel 4915112345678).", "Der Chat muss in der WhatsApp-Brücke freigeschaltet sein, sonst verwirft die Brücke die Nachricht. Schreiben Sie der Brücke vorher einmal von dieser Nummer."],
    slack: ["Öffnen Sie in Slack den Kanal (oder Ihre Direktnachricht mit der App) und dessen Details.", "Ganz unten steht die Kanal-ID. Sie beginnt mit C für einen Kanal oder D für eine Direktnachricht. Tragen Sie sie hier ein."],
    signal: ["Tragen Sie Ihre Telefonnummer im internationalen Format mit Pluszeichen ein (zum Beispiel +4915112345678).", "Schreiben Sie der Signal-Brücke vorher einmal von dieser Nummer."],
    teams: ["Tragen Sie die Konversations-ID des Chats ein, in den die Teams-Brücke schreiben soll, wie in den Brücken-Einstellungen angezeigt.", "Wenn Sie unsicher sind, fragen Sie die Person, die die Teams-Brücke eingerichtet hat."],
  },
  incidents: "Gemeldete Vorfälle", noIncidents: "Es wurde nichts gemeldet.", off: "Vorfallsmeldungen sind ausgeschaltet.",
  hits24: (n) => `${n}-mal in den letzten 24 Stunden gesperrt`,
  reason: { self_harm: "Selbstverletzung", grooming: "Grooming", repeated: "Wiederholt gesperrt" },
  kind: { prompt: "in einer Nachricht", tool: "bei einer Aktion", response: "in einer Antwort" },
  detailNote: "Mehr Angaben helfen bei der Entscheidung über eine Freigabe, weniger schont die Privatsphäre des Kindes.",
};

export const NOTIFY_TEXT: Record<Lang, NotifyText> = { en: EN, de: DE };
