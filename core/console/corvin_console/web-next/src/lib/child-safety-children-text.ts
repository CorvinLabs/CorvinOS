/** Texts of the per-child PIN entry and the parent's "Children" tab (en/de). */
import type { Lang } from "./child-safety-text";

export interface ChildrenText {
  tab: string; enterTitle: string; pin: string; start: string; wrongPin: string; hello: (n: string) => string; imDone: string;
  until: string; tryLater: (s: number) => string;
  intro: string; none: string; name: string; profile: string; add: string; added: (n: string, pin: string) => string; handOver: string;
  showPin: string; hidePin: string; pinShown: string; newPin: string; remove: string; confirmRemove: (n: string) => string;
  schedule: string; editSchedule: string; closeSchedule: string; active: string; pinNote: string; fallback: string; save: string; saved: string;
  forChild: (n: string) => string; max: string;
}

const EN: ChildrenText = {
  tab: "Children", enterTitle: "Who is using this?", pin: "Your PIN", start: "Start", wrongPin: "That PIN did not work.",
  hello: (n) => `Hello ${n}!`, imDone: "I'm done", until: "until", tryLater: (s) => `Try again in ${s} s`,
  intro: "Each child gets their own PIN, profile and times. A child types the PIN on this page to start; until then the settings of the main profile apply.",
  none: "No children yet.", name: "Name", profile: "Profile", add: "Add child", added: (n, pin) => `${n} was added. PIN: ${pin}`,
  handOver: "Give this PIN to the child. You can show it again here if it is forgotten.",
  showPin: "Show PIN", hidePin: "Hide PIN", pinShown: "PIN", newPin: "New PIN", remove: "Remove", confirmRemove: (n) => `Remove ${n}? Their PIN stops working and their releases end.`,
  schedule: "Times", editSchedule: "Times", closeSchedule: "Close", active: "using it now",
  pinNote: "PINs are stored so you can show them again. They are kept out of reach of the protected person while a child profile is active.",
  fallback: "Without a PIN, the main profile and times apply.", save: "Save", saved: "Saved.", forChild: (n) => `Times for ${n}`, max: "The limit of children is reached.",
};

const DE: ChildrenText = {
  tab: "Kinder", enterTitle: "Wer benutzt das gerade?", pin: "Deine PIN", start: "Los", wrongPin: "Diese PIN stimmt nicht.",
  hello: (n) => `Hallo ${n}!`, imDone: "Ich bin fertig", until: "bis", tryLater: (s) => `Versuche es in ${s} s erneut`,
  intro: "Jedes Kind bekommt eine eigene PIN, ein eigenes Profil und eigene Zeiten. Das Kind gibt die PIN auf dieser Seite ein; bis dahin gelten die Einstellungen des Hauptprofils.",
  none: "Noch keine Kinder.", name: "Name", profile: "Profil", add: "Kind hinzufügen", added: (n, pin) => `${n} wurde hinzugefügt. PIN: ${pin}`,
  handOver: "Geben Sie dem Kind diese PIN. Sie können sie hier jederzeit erneut anzeigen, falls sie vergessen wird.",
  showPin: "PIN anzeigen", hidePin: "PIN verbergen", pinShown: "PIN", newPin: "Neue PIN", remove: "Entfernen", confirmRemove: (n) => `${n} entfernen? Die PIN wird ungültig und Freigaben enden.`,
  schedule: "Zeiten", editSchedule: "Zeiten", closeSchedule: "Schließen", active: "nutzt es gerade",
  pinNote: "PINs werden gespeichert, damit Sie sie erneut anzeigen können. Solange ein Kinderprofil aktiv ist, sind sie für die geschützte Person nicht erreichbar.",
  fallback: "Ohne PIN gelten das Hauptprofil und seine Zeiten.", save: "Speichern", saved: "Gespeichert.", forChild: (n) => `Zeiten für ${n}`, max: "Die Höchstzahl an Kindern ist erreicht.",
};

export const CHILDREN_TEXT: Record<Lang, ChildrenText> = { en: EN, de: DE };
