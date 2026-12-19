import { execFileSync } from "node:child_process";

export function readAuditToken(name) {
  const helper = { linux: "gpg-secret", darwin: "keychain-secret" }[process.platform];
  if (!helper) throw new Error(`Unsupported platform for token lookup: ${process.platform}`);

  const token = execFileSync(helper, ["get", name], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "inherit"],
  }).trim();
  if (!token) throw new Error(`${helper} returned an empty token for ${name}`);
  return token;
}
