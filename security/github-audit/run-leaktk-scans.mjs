#!/usr/bin/env node

import { spawn } from "node:child_process";
import { chmod, mkdir, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { readAuditToken } from "./github-audit-token.mjs";

function usage() {
  process.stdout.write(`Usage:
  run-leaktk-scans.mjs --org ORGANIZATION [options]

Scan active, non-template repositories in a GitHub organization with LeakTK.

Options:
  --org NAME                 GitHub organization to scan (required)
  --secret-name NAME         Local token entry (default: github/ORG/org-read)
  --keychain-secret NAME     Alias for --secret-name
  --public-only              Scan public repositories without a GitHub token
  --output DIRECTORY         Results directory (default: a timestamped directory
                             under ~/Codex/leaktk-scans/NAME)
  --repo NAME                Scan only this repository; repeat to select several
  --limit NUMBER             Maximum repositories to inventory (default: 1000)
  --inventory-only           List selected repositories without running LeakTK
  -h, --help                 Show this help

Examples:
  run-leaktk-scans.mjs --org vllm-project --public-only --inventory-only
  run-leaktk-scans.mjs --org vllm-project --repo vllm --repo speculators
  run-leaktk-scans.mjs --org example --secret-name github/example/org-read

The result files contain raw LeakTK findings and may include live secrets.
`);
}

function fail(message) {
  process.stderr.write(`ERROR: ${message}\n`);
  process.exitCode = 2;
  throw new Error(message);
}

function optionValue(argumentsList, index, option) {
  const value = argumentsList[index + 1];
  if (!value || value.startsWith("-")) fail(`${option} requires a value`);
  return value;
}

function parseArguments(argumentsList) {
  const options = {
    org: "",
    secretName: "",
    output: "",
    repositories: [],
    limit: 1000,
    inventoryOnly: false,
    publicOnly: false,
  };

  for (let index = 0; index < argumentsList.length; index += 1) {
    const argument = argumentsList[index];
    switch (argument) {
      case "-h":
      case "--help":
        usage();
        return null;
      case "--org":
        options.org = optionValue(argumentsList, index, argument);
        index += 1;
        break;
      case "--secret-name":
      case "--keychain-secret":
        options.secretName = optionValue(argumentsList, index, argument);
        index += 1;
        break;
      case "--output":
        options.output = optionValue(argumentsList, index, argument);
        index += 1;
        break;
      case "--repo":
        options.repositories.push(optionValue(argumentsList, index, argument));
        index += 1;
        break;
      case "--limit": {
        const value = optionValue(argumentsList, index, argument);
        if (!/^\d+$/.test(value) || Number(value) < 1) {
          fail("--limit must be a positive integer");
        }
        options.limit = Number(value);
        index += 1;
        break;
      }
      case "--inventory-only":
        options.inventoryOnly = true;
        break;
      case "--public-only":
        options.publicOnly = true;
        break;
      default:
        fail(`unknown option: ${argument}`);
    }
  }

  if (!options.org) fail("--org is required");
  if (!/^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,38})$/.test(options.org)) {
    fail(`invalid GitHub organization name: ${options.org}`);
  }
  for (const repository of options.repositories) {
    if (!/^[A-Za-z0-9_.-]+$/.test(repository)) {
      fail(`invalid GitHub repository name: ${repository}`);
    }
  }

  options.repositories = [...new Set(options.repositories)];
  options.secretName ||= `github/${options.org}/org-read`;
  if (!options.output) {
    const timestamp = new Date().toISOString().replaceAll(":", "-").replace(".000Z", "Z");
    options.output = path.join(
      os.homedir(),
      "Codex",
      "leaktk-scans",
      options.org,
      timestamp,
    );
  }
  options.output = path.resolve(options.output);
  return options;
}

function capture(command, argumentsList, options = {}) {
  return new Promise((resolve, reject) => {
    const child = spawn(command, argumentsList, {
      stdio: ["ignore", "pipe", "pipe"],
      ...options,
    });
    let stdout = "";
    let stderr = "";

    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk) => { stdout += chunk; });
    child.stderr.on("data", (chunk) => { stderr += chunk; });
    child.on("error", reject);
    child.on("close", (code) => {
      if (code === 0) {
        resolve(stdout);
      } else {
        reject(new Error(`${command} exited ${code}: ${stderr.trim()}`));
      }
    });
  });
}

async function writePrivate(filePath, contents) {
  await writeFile(filePath, contents, { mode: 0o600 });
  await chmod(filePath, 0o600);
}

async function fetchPublicRepositoryInventory(org, limit) {
  const repositories = [];
  while (repositories.length < limit) {
    const pageSize = Math.min(100, limit - repositories.length);
    const page = Math.floor(repositories.length / 100) + 1;
    const response = await fetch(
      `https://api.github.com/orgs/${encodeURIComponent(org)}/repos`
        + `?type=public&sort=full_name&per_page=${pageSize}&page=${page}`,
      {
        headers: {
          Accept: "application/vnd.github+json",
          "User-Agent": "ci-infra-run-leaktk-scans",
          "X-GitHub-Api-Version": "2022-11-28",
        },
      },
    );
    if (!response.ok) {
      throw new Error(
        `GitHub public repository inventory failed: HTTP ${response.status} ${response.statusText}`,
      );
    }
    const pageRepositories = await response.json();
    if (!Array.isArray(pageRepositories)) {
      throw new Error("GitHub public repository inventory returned invalid JSON");
    }
    repositories.push(...pageRepositories.map((repository) => ({
      name: repository.name,
      isArchived: repository.archived,
      isTemplate: repository.is_template,
      isPrivate: repository.private,
      url: repository.html_url,
    })));
    if (pageRepositories.length < pageSize) break;
  }
  return repositories.slice(0, limit);
}

function runLeakTk(repository, githubToken) {
  return new Promise((resolve, reject) => {
    const url = `${repository.url}.git`;
    const environment = {
      ...process.env,
      GIT_TERMINAL_PROMPT: "0",
    };
    if (githubToken) {
      Object.assign(environment, {
        GH_TOKEN: githubToken,
        GIT_CONFIG_COUNT: "1",
        GIT_CONFIG_KEY_0: "credential.https://github.com.helper",
        GIT_CONFIG_VALUE_0: "!gh auth git-credential",
      });
    } else {
      delete environment.GH_TOKEN;
      delete environment.GITHUB_TOKEN;
    }
    const child = spawn("leaktk", ["scan", "--format", "json", url], {
      stdio: ["ignore", "pipe", "pipe"],
      env: environment,
    });
    let stdout = "";
    let stderr = "";

    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk) => { stdout += chunk; });
    child.stderr.on("data", (chunk) => {
      stderr += chunk;
      for (const line of chunk.trimEnd().split("\n")) {
        if (line) process.stderr.write(`[${repository.name}] ${line}\n`);
      }
    });
    child.on("error", reject);
    child.on("close", (code) => {
      if (code !== 0) {
        reject(new Error(`${repository.name}: LeakTK exited ${code}; logs: ${stderr.trim()}`));
        return;
      }
      try {
        resolve({ raw: stdout, parsed: JSON.parse(stdout) });
      } catch {
        reject(new Error(`${repository.name}: LeakTK returned invalid JSON`));
      }
    });
  });
}

const findingCsvColumns = [
  "repository",
  "visibility",
  "finding_id",
  "kind",
  "secret",
  "match",
  "entropy",
  "date",
  "rule_id",
  "rule_description",
  "rule_tags",
  "commit",
  "path",
  "start_line",
  "start_column",
  "end_line",
  "end_column",
  "contact_name",
  "contact_email",
  "fingerprint",
  "commit_message",
  "notes_json",
];
const summaryCsvColumns = ["repository", "visibility", "status", "findings"];

function csvCell(value) {
  const text = value === null || value === undefined ? "" : String(value);
  const spreadsheetSafeText = /^[=+\-@\t\r]/.test(text) ? `'${text}` : text;
  return `"${spreadsheetSafeText.replaceAll('"', '""')}"`;
}

function csvDocument(columns, rows) {
  const lines = [
    columns.map(csvCell).join(","),
    ...rows.map((row) => columns.map((column) => csvCell(row[column])).join(",")),
  ];
  return `${lines.join("\n")}\n`;
}

function remediationFinding(repository, finding) {
  return {
    repository: repository.repository,
    visibility: repository.visibility,
    finding_id: finding.id,
    kind: finding.kind,
    secret: finding.secret,
    match: finding.match,
    entropy: finding.entropy,
    date: finding.date,
    rule_id: finding.rule?.id,
    rule_description: finding.rule?.description,
    rule_tags: Array.isArray(finding.rule?.tags) ? finding.rule.tags.join(";") : "",
    commit: finding.location?.version,
    path: finding.location?.path,
    start_line: finding.location?.start?.line,
    start_column: finding.location?.start?.column,
    end_line: finding.location?.end?.line,
    end_column: finding.location?.end?.column,
    contact_name: finding.contact?.name,
    contact_email: finding.contact?.email,
    fingerprint: finding.notes?.gitleaks_fingerprint,
    commit_message: finding.notes?.commit_message,
    notes_json: JSON.stringify(finding.notes ?? {}),
  };
}

async function main() {
  const options = parseArguments(process.argv.slice(2));
  if (!options) return;

  let githubToken = "";
  try {
    let repositoryInventory;
    if (options.publicOnly) {
      repositoryInventory = await fetchPublicRepositoryInventory(options.org, options.limit);
    } else {
      githubToken = readAuditToken(options.secretName);
      repositoryInventory = JSON.parse(await capture(
        "gh",
        [
          "repo", "list", options.org,
          "--limit", String(options.limit),
          "--json", "name,isArchived,isTemplate,isPrivate,url",
        ],
        { env: { ...process.env, GH_TOKEN: githubToken } },
      ));
    }
    const requestedRepositories = new Set(options.repositories);
    const repositories = repositoryInventory
      .filter((repository) => !repository.isArchived && !repository.isTemplate)
      .filter((repository) => (
        requestedRepositories.size === 0 || requestedRepositories.has(repository.name)
      ))
      .sort((left, right) => left.name.localeCompare(right.name));

    if (requestedRepositories.size > 0) {
      const foundRepositories = new Set(repositories.map((repository) => repository.name));
      const missingRepositories = [...requestedRepositories]
        .filter((repository) => !foundRepositories.has(repository));
      if (missingRepositories.length > 0) {
        throw new Error(
          `requested repositories were not found or are archived/templates: ${missingRepositories.join(", ")}`,
        );
      }
    }
    if (repositories.length === 0) throw new Error("no repositories selected");

    process.stdout.write(`${repositories.map((repository) => (
      `${options.org}/${repository.name}\t${repository.isPrivate ? "private" : "public"}`
    )).join("\n")}\n`);
    process.stderr.write(`SELECTED: ${repositories.length} repositories in ${options.org}\n`);
    if (options.inventoryOnly) return;

    await mkdir(options.output, { recursive: true, mode: 0o700 });
    await chmod(options.output, 0o700);
    process.stderr.write(`RESULTS: ${options.output}\n`);

    const summary = [];
    const combinedFindings = [];
    for (const [index, repository] of repositories.entries()) {
      process.stderr.write(
        `SCAN ${index + 1}/${repositories.length}: ${options.org}/${repository.name}\n`,
      );
      try {
        const response = await runLeakTk(repository, githubToken);
        const findings = Array.isArray(response.parsed.results) ? response.parsed.results : [];
        const report = {
          repository: `${options.org}/${repository.name}`,
          visibility: repository.isPrivate ? "private" : "public",
          scanned_url: `${repository.url}.git`,
          scanned_at: new Date().toISOString(),
          finding_count: findings.length,
          findings,
        };
        const fileName = repository.name.replaceAll("/", "_");
        await writePrivate(path.join(options.output, `${fileName}.json`), response.raw);
        const remediationFindings = findings.map((finding) => remediationFinding(report, finding));
        combinedFindings.push(...remediationFindings);
        await writePrivate(
          path.join(options.output, `${fileName}.csv`),
          csvDocument(findingCsvColumns, remediationFindings),
        );
        summary.push({
          repository: report.repository,
          visibility: report.visibility,
          status: "complete",
          findings: report.finding_count,
        });
        process.stderr.write(`DONE ${report.repository}: ${report.finding_count} findings\n`);
      } catch (error) {
        summary.push({
          repository: `${options.org}/${repository.name}`,
          visibility: repository.isPrivate ? "private" : "public",
          status: "failed",
          findings: null,
          error: error.message,
        });
        process.stderr.write(`FAILED ${options.org}/${repository.name}: ${error.message}\n`);
      }

      await writePrivate(
        path.join(options.output, "summary.json"),
        `${JSON.stringify({ updated_at: new Date().toISOString(), repositories: summary }, null, 2)}\n`,
      );
      await writePrivate(
        path.join(options.output, "summary.csv"),
        csvDocument(summaryCsvColumns, summary),
      );
      await writePrivate(
        path.join(options.output, `${options.org}-all-findings.csv`),
        csvDocument(findingCsvColumns, combinedFindings),
      );
    }

    const failed = summary.filter((item) => item.status === "failed").length;
    const findings = summary.reduce((total, item) => total + (item.findings ?? 0), 0);
    process.stderr.write(
      `FINISHED: ${summary.length - failed} complete, ${failed} failed, ${findings} findings\n`,
    );
    process.exitCode = failed === 0 ? 0 : 1;
  } finally {
    githubToken = "";
  }
}

main().catch((error) => {
  if (process.exitCode !== 2) {
    process.stderr.write(`ERROR: ${error.message}\n`);
    process.exitCode = 1;
  }
});
