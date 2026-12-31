/**
 * Child Safety page text, English and German (T-0006), plus the password-manager rule for the parent password.
 *
 * Language: an explicit choice made on the page (kept in this browser) wins, then the document language the
 * installer seeded (`<html lang>`), then English - the installation default. Messages that come from the server
 * (a refused password, a locked login) stay as the server wrote them.
 *
 * Password manager (the page's one real trap): a browser or password manager that remembers the parent password lets
 * whoever uses that browser log in to the parent area and release blocked things for themselves. So the rule follows the
 * protected people: with a child profile the password field asks the manager NOT to save or fill it, offers no
 * "show password" and carries a warning; with adults only (profile `novice`) showing it and saving it is useful and
 * allowed. The profile can change later (a child is added), so every caller derives this from the CURRENT profile.
 */
import * as React from "react";
import type { Profile } from "./api/child-safety";

export type Lang = "en" | "de";
const KEY = "corvin.child-safety.lang";

export function detectLang(): Lang {
  try {
    const saved = window.localStorage.getItem(KEY);
    if (saved === "en" || saved === "de") return saved;
  } catch { /* storage blocked: fall through */ }
  const doc = (typeof document !== "undefined" ? document.documentElement.lang : "") || "";
  return doc.toLowerCase().startsWith("de") ? "de" : "en";
}

export function useLang(): [Lang, (l: Lang) => void] {
  const [lang, setLang] = React.useState<Lang>(detectLang);
  const set = React.useCallback((l: Lang) => {
    try { window.localStorage.setItem(KEY, l); } catch { /* not persisted, still applied */ }
    setLang(l);
  }, []);
  return [lang, set];
}

/** True when a child is among the protected people - the parent password must not be remembered or revealed. */
export const hasChild = (p: Profile): boolean => p !== "novice";

/** Attributes for a parent-password input. With a child profile every common password manager is asked to keep out. */
export function passwordAttrs(profile: Profile, purpose: "new" | "current"): Record<string, string> {
  if (hasChild(profile)) {
    return { autoComplete: "off", "data-lpignore": "true", "data-1p-ignore": "true", "data-bwignore": "true", "data-form-type": "other" };
  }
  return { autoComplete: purpose === "new" ? "new-password" : "current-password" };
}

export interface Text {
  lang: string; toggle: string;
  profile: Record<Profile, { name: string; text: string }>;
  days: Record<string, string>;
  loading: string; loadError: (e: string) => string; open: string; closed: string;
  recoveryTitle: string; recoveryBody: string; recoveryAck: string; continue: string;
  profileLabel: (name: string) => string; protectionOff: string; closedWord: string;
  setupTitle: string; setupInfo: string; profileWord: string; parentPassword: string; repeatPassword: string; turnOn: string;
  show: string; hide: string;
  pmChild: string; pmAdult: string; pmSwitchToChild: string;
  parentArea: string; tooMany: (t: string) => string; logIn: string; forgot: string; recoveryCode: string;
  newParentPassword: string; resetPassword: string; back: string;
  tabs: Record<"Access" | "Schedule" | "Children" | "Requests" | "Settings", string>; logout: string;
  protection: string; protectionHint: string; protectionOn: string; rightNow: string; lockUntil: string;
  lockFor: (m: number) => string; allowFor: (m: number) => string; backToSchedule: string; duration: string;
  lockedManually: string; releasedManually: string; until: string; untilYouChange: string; schedulePaused: string;
  noTimes: string; outsideClosed: string; closedLower: string; add: string; copyMonday: string; clearAll: string;
  timeZone: string; tzPlaceholder: string; saved: string; saveSchedule: string; removeWindow: (i: number, d: string) => string;
  startN: (d: string, i: number) => string; endN: (d: string, i: number) => string;
  waiting: string; nothingBlocked: string; blocked: string; release: string; keepBlocked: string; releaseFor: string;
  releasedNow: string; noReleases: string; endNow: string; neverRelease: string;
  saveProfile: string; changePassword: string; currentPassword: string; newPassword: string; repeatNewPassword: string;
  loggedOutAfter: string;
  minutes: (v: number) => string;
  // helpers
  pw: { short: (n: number) => string; simple: string; mismatch: string };
  sched: { atMost: (d: string, n: number) => string; hhmm: (d: string) => string; order: (d: string) => string; overlap: (d: string) => string };
  access: { protection_off: string; in_window: string; outside_window: string; open_default: string; closed_default: string; parentUnlocked: (u: string) => string; parentLocked: (u: string) => string };
  target: Record<string, string>;
  secShort: string; minShort: string;
}

// The two dictionaries are built from one shape so a missing key is a compile error in either language.
const EN: Text = {
  lang: "English", toggle: "Deutsch",
  profile: {
    child_6_9: { name: "Young child (6-9)", text: "Conversation only. Files, internet, commands and other systems are blocked unless you release them." },
    teen_10_15: { name: "Teenager (10-15)", text: "Most things work. Commands, sending to other systems, databases and automations are blocked; personal data and risky contacts are filtered." },
    novice: { name: "Beginner / adult", text: "Everything works. Destructive commands, passwords in chat and payment scams are stopped." },
  },
  days: { mon: "Monday", tue: "Tuesday", wed: "Wednesday", thu: "Thursday", fri: "Friday", sat: "Saturday", sun: "Sunday" },
  loading: "Loading", loadError: (e) => `Could not load Child Safety: ${e}`, open: "Open", closed: "Closed",
  recoveryTitle: "Your recovery code - shown only once",
  recoveryBody: "If you forget the parent password, this code is the only way to reset it. Write it down and keep it away from the child.",
  recoveryAck: "I have saved the recovery code", continue: "Continue",
  profileLabel: (n) => `Profile: ${n}.`, protectionOff: "Protection is switched off.", closedWord: "closed",
  setupTitle: "Set up protection",
  setupInfo: "Set this up yourself before you hand the device over: whoever completes this step is the parent. The password stays on this machine and is stored only as a salted hash.",
  profileWord: "Profile", parentPassword: "Parent password", repeatPassword: "Repeat password", turnOn: "Turn on protection",
  show: "Show password", hide: "Hide password",
  pmChild: "Do not let a browser or password manager remember this password on a device the child can use. If it is filled in automatically, the child can log in here and release blocked things for themselves. Type it in each time, or keep it only in a password manager that the child cannot open.",
  pmAdult: "Only adults are protected here, so showing the password and saving it in a password manager is fine. If you later add a child, this changes: the option to show it disappears and you will be asked not to let it be remembered.",
  pmSwitchToChild: "A child is being added. If the parent password was saved in a browser or password manager, delete that entry and choose a new password afterwards - otherwise the child can use it to release blocked things.",
  parentArea: "Parent area", tooMany: (t) => `Too many attempts. Try again in ${t}.`, logIn: "Log in",
  forgot: "Forgot password", recoveryCode: "Recovery code", newParentPassword: "New parent password",
  resetPassword: "Reset password", back: "Back",
  tabs: { Access: "Access", Schedule: "Schedule", Children: "Children", Requests: "Requests", Settings: "Settings" },
  logout: "Log out of parent area",
  protection: "Protection", protectionHint: "Switch everything below on or off.", protectionOn: "Protection on",
  rightNow: "Right now", lockUntil: "Lock until I unlock", lockFor: (m) => `Lock for ${m} min`,
  allowFor: (m) => `Allow for ${m} min`, backToSchedule: "Back to the schedule", duration: "Duration",
  lockedManually: "Locked", releasedManually: "Released", until: "until", untilYouChange: "until you change it",
  schedulePaused: "The schedule is paused meanwhile.",
  noTimes: "No times set - usage is not limited by the clock.",
  outsideClosed: "Outside the listed times the system is closed. A day with no time is closed all day.",
  closedLower: "closed", add: "Add", copyMonday: "Copy Monday to weekdays", clearAll: "Clear all",
  timeZone: "Time zone", tzPlaceholder: "local or Europe/Berlin", saved: "Saved.", saveSchedule: "Save schedule",
  removeWindow: (i, d) => `Remove window ${i} on ${d}`, startN: (d, i) => `${d} start ${i}`, endN: (d, i) => `${d} end ${i}`,
  waiting: "Waiting for you", nothingBlocked: "Nothing was blocked that needs a decision.", blocked: "Blocked",
  release: "Release", keepBlocked: "Keep blocked", releaseFor: "Release for", releasedNow: "Released right now",
  noReleases: "No active releases.", endNow: "End now",
  neverRelease: "Self-harm and grooming protections can never be released. The system records what was blocked (the kind of thing and when), never what was written.",
  saveProfile: "Save profile", changePassword: "Change parent password", currentPassword: "Current password",
  newPassword: "New password", repeatNewPassword: "Repeat new password",
  loggedOutAfter: "You are logged out of the parent area afterwards.",
  minutes: (v) => (v >= 60 ? `${v / 60} h` : `${v} min`),
  pw: { short: (n) => `At least ${n} characters`, simple: "Too simple", mismatch: "The passwords do not match" },
  sched: {
    atMost: (d, n) => `${d}: at most ${n} windows`, hhmm: (d) => `${d}: enter times as HH:MM`,
    order: (d) => `${d}: the start must be before the end`, overlap: (d) => `${d}: windows overlap`,
  },
  access: {
    protection_off: "Protection is off", in_window: "Open - inside the allowed time", outside_window: "Closed - outside the allowed time",
    open_default: "Open - no time limits set", closed_default: "Closed",
    parentUnlocked: (u) => `Open - released by a parent${u ? ` until ${u}` : ""}`,
    parentLocked: (u) => `Locked by a parent${u ? ` until ${u}` : " until a parent unlocks"}`,
  },
  target: {
    web: "Internet and browser", shell: "Commands (shell)", fs_write: "Writing files", forge: "Creating tools",
    send: "Sending messages to other systems", datasource: "Databases", orchestration: "Automated workflows",
    other: "Other tools", personal_data: "Sharing personal data", secret: "Passwords and card numbers",
    scam_payment: "Payment requests", access: "Usage time",
  },
  secShort: "s", minShort: "min",
};

const DE: Text = {
  lang: "Deutsch", toggle: "English",
  profile: {
    child_6_9: { name: "Kleines Kind (6-9)", text: "Nur Unterhaltung. Dateien, Internet, Befehle und andere Systeme sind gesperrt, bis Sie sie freigeben." },
    teen_10_15: { name: "Jugendliche (10-15)", text: "Das meiste funktioniert. Befehle, Senden an andere Systeme, Datenbanken und Automatisierungen sind gesperrt; persönliche Daten und riskante Kontakte werden gefiltert." },
    novice: { name: "Einsteiger / Erwachsene", text: "Alles funktioniert. Zerstörerische Befehle, Passwörter im Chat und Zahlungsbetrug werden gestoppt." },
  },
  days: { mon: "Montag", tue: "Dienstag", wed: "Mittwoch", thu: "Donnerstag", fri: "Freitag", sat: "Samstag", sun: "Sonntag" },
  loading: "Wird geladen", loadError: (e) => `Child Safety konnte nicht geladen werden: ${e}`, open: "Offen", closed: "Gesperrt",
  recoveryTitle: "Ihr Wiederherstellungscode - wird nur einmal angezeigt",
  recoveryBody: "Wenn Sie das Eltern-Passwort vergessen, ist dieser Code der einzige Weg, es zurückzusetzen. Schreiben Sie ihn auf und bewahren Sie ihn außerhalb der Reichweite des Kindes auf.",
  recoveryAck: "Ich habe den Wiederherstellungscode gesichert", continue: "Weiter",
  profileLabel: (n) => `Profil: ${n}.`, protectionOff: "Der Schutz ist ausgeschaltet.", closedWord: "gesperrt",
  setupTitle: "Schutz einrichten",
  setupInfo: "Richten Sie das selbst ein, bevor Sie das Gerät übergeben: Wer diesen Schritt abschließt, ist der Elternteil. Das Passwort bleibt auf diesem Rechner und wird nur als gesalzener Hash gespeichert.",
  profileWord: "Profil", parentPassword: "Eltern-Passwort", repeatPassword: "Passwort wiederholen", turnOn: "Schutz einschalten",
  show: "Passwort anzeigen", hide: "Passwort verbergen",
  pmChild: "Lassen Sie dieses Passwort nicht von einem Browser oder Passwortmanager auf einem Gerät merken, das das Kind benutzen kann. Wird es automatisch eingetragen, kann sich das Kind hier anmelden und gesperrte Dinge selbst freigeben. Geben Sie es jedes Mal neu ein oder bewahren Sie es nur in einem Passwortmanager auf, den das Kind nicht öffnen kann.",
  pmAdult: "Hier sind nur Erwachsene geschützt, daher ist es in Ordnung, das Passwort anzuzeigen und in einem Passwortmanager zu speichern. Fügen Sie später ein Kind hinzu, ändert sich das: Die Anzeige entfällt, und Sie werden gebeten, das Passwort nicht merken zu lassen.",
  pmSwitchToChild: "Es wird ein Kind hinzugefügt. Wurde das Eltern-Passwort in einem Browser oder Passwortmanager gespeichert, löschen Sie diesen Eintrag und wählen danach ein neues Passwort - sonst kann das Kind damit gesperrte Dinge freigeben.",
  parentArea: "Elternbereich", tooMany: (t) => `Zu viele Versuche. Bitte in ${t} erneut versuchen.`, logIn: "Anmelden",
  forgot: "Passwort vergessen", recoveryCode: "Wiederherstellungscode", newParentPassword: "Neues Eltern-Passwort",
  resetPassword: "Passwort zurücksetzen", back: "Zurück",
  tabs: { Access: "Zugang", Schedule: "Zeitplan", Children: "Kinder", Requests: "Anfragen", Settings: "Einstellungen" },
  logout: "Aus dem Elternbereich abmelden",
  protection: "Schutz", protectionHint: "Alles darunter ein- oder ausschalten.", protectionOn: "Schutz an",
  rightNow: "Jetzt", lockUntil: "Sperren, bis ich entsperre", lockFor: (m) => `${m} Min. sperren`,
  allowFor: (m) => `${m} Min. erlauben`, backToSchedule: "Zurück zum Zeitplan", duration: "Dauer",
  lockedManually: "Gesperrt", releasedManually: "Freigegeben", until: "bis", untilYouChange: "bis Sie es ändern",
  schedulePaused: "Der Zeitplan ruht solange.",
  noTimes: "Keine Zeiten festgelegt - die Nutzung ist nicht an die Uhrzeit gebunden.",
  outsideClosed: "Außerhalb der genannten Zeiten ist das System gesperrt. Ein Tag ohne Zeit ist ganztägig gesperrt.",
  closedLower: "gesperrt", add: "Hinzufügen", copyMonday: "Montag auf Werktage kopieren", clearAll: "Alles löschen",
  timeZone: "Zeitzone", tzPlaceholder: "local oder Europe/Berlin", saved: "Gespeichert.", saveSchedule: "Zeitplan speichern",
  removeWindow: (i, d) => `Zeitfenster ${i} am ${d} entfernen`, startN: (d, i) => `${d} Beginn ${i}`, endN: (d, i) => `${d} Ende ${i}`,
  waiting: "Wartet auf Sie", nothingBlocked: "Es wurde nichts gesperrt, das eine Entscheidung braucht.", blocked: "Gesperrt",
  release: "Freigeben", keepBlocked: "Gesperrt lassen", releaseFor: "Freigeben für", releasedNow: "Gerade freigegeben",
  noReleases: "Keine aktiven Freigaben.", endNow: "Jetzt beenden",
  neverRelease: "Schutz vor Selbstverletzung und Grooming lässt sich nie freigeben. Das System speichert, was gesperrt wurde (die Art und den Zeitpunkt), nie was geschrieben wurde.",
  saveProfile: "Profil speichern", changePassword: "Eltern-Passwort ändern", currentPassword: "Aktuelles Passwort",
  newPassword: "Neues Passwort", repeatNewPassword: "Neues Passwort wiederholen",
  loggedOutAfter: "Danach werden Sie aus dem Elternbereich abgemeldet.",
  minutes: (v) => (v >= 60 ? `${v / 60} Std.` : `${v} Min.`),
  pw: { short: (n) => `Mindestens ${n} Zeichen`, simple: "Zu einfach", mismatch: "Die Passwörter stimmen nicht überein" },
  sched: {
    atMost: (d, n) => `${d}: höchstens ${n} Zeitfenster`, hhmm: (d) => `${d}: Zeiten als HH:MM eingeben`,
    order: (d) => `${d}: der Beginn muss vor dem Ende liegen`, overlap: (d) => `${d}: Zeitfenster überschneiden sich`,
  },
  access: {
    protection_off: "Der Schutz ist aus", in_window: "Offen - innerhalb der erlaubten Zeit", outside_window: "Gesperrt - außerhalb der erlaubten Zeit",
    open_default: "Offen - keine Zeitgrenzen festgelegt", closed_default: "Gesperrt",
    parentUnlocked: (u) => `Offen - von einem Elternteil freigegeben${u ? ` bis ${u}` : ""}`,
    parentLocked: (u) => `Von einem Elternteil gesperrt${u ? ` bis ${u}` : " bis ein Elternteil entsperrt"}`,
  },
  target: {
    web: "Internet und Browser", shell: "Befehle (Shell)", fs_write: "Dateien schreiben", forge: "Werkzeuge erstellen",
    send: "Nachrichten an andere Systeme senden", datasource: "Datenbanken", orchestration: "Automatisierte Abläufe",
    other: "Sonstige Werkzeuge", personal_data: "Persönliche Daten weitergeben", secret: "Passwörter und Kartennummern",
    scam_payment: "Zahlungsaufforderungen", access: "Nutzungszeit",
  },
  secShort: "s", minShort: "Min.",
};

export const TEXT: Record<Lang, Text> = { en: EN, de: DE };
