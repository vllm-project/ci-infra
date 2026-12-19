#!/usr/bin/env node

import { chmod, mkdir, readdir, readFile, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { readAuditToken } from "./github-audit-token.mjs";

function usage() {
  process.stdout.write(`Usage:
  collect-github-user-activity.mjs --org ORG --user LOGIN [options]

Collect a read-only GitHub activity snapshot for later offline analysis.

Options:
  --org NAME                 GitHub organization to scope activity (required)
  --user LOGIN               GitHub username to investigate (required)
  --start-date YYYY-MM-DD    Beginning of evidence window, inclusive (required)
  --end-date YYYY-MM-DD      End of evidence window, inclusive (required)
  --since YYYY-MM-DD         Alias for --start-date
  --until YYYY-MM-DD         Alias for --end-date
  --secret-name NAME         Local token entry (default: github/ORG/audit)
  --keychain-secret NAME     Alias for --secret-name
  --output DIRECTORY         New or partial snapshot directory; stages from a
                             matching snapshot are reused (default: timestamped directory
                             under ~/Codex/github-user-activity/ORG/LOGIN)
  -h, --help                 Show this help

The collector does not modify GitHub, run LeakTK, or draw conclusions. Raw API
records may contain private organization metadata and are written mode 0600.
`);
}

function argumentError(message) {
  const error = new Error(message);
  error.isArgumentError = true;
  throw error;
}

function optionValue(argumentsList, index, option) {
  const value = argumentsList[index + 1];
  if (!value || value.startsWith("-")) argumentError(`${option} requires a value`);
  return value;
}

function parseArguments(argumentsList) {
  const options = {
    org: "",
    user: "",
    since: "",
    until: "",
    secretName: "",
    output: "",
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
      case "--user":
        options.user = optionValue(argumentsList, index, argument);
        index += 1;
        break;
      case "--start-date":
      case "--since":
        options.since = optionValue(argumentsList, index, argument);
        index += 1;
        break;
      case "--end-date":
      case "--until":
        options.until = optionValue(argumentsList, index, argument);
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
      default:
        argumentError(`unknown option: ${argument}`);
    }
  }

  if (!options.org) argumentError("--org is required");
  if (!options.user) argumentError("--user is required");
  if (!options.since) argumentError("--start-date is required");
  if (!options.until) argumentError("--end-date is required");
  const githubNamePattern = /^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,38})$/;
  if (!githubNamePattern.test(options.org)) {
    argumentError(`invalid GitHub organization name: ${options.org}`);
  }
  if (!githubNamePattern.test(options.user)) {
    argumentError(`invalid GitHub username: ${options.user}`);
  }
  for (const [option, value] of [
    ["--start-date", options.since],
    ["--end-date", options.until],
  ]) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value) || Number.isNaN(Date.parse(`${value}T00:00:00Z`))) {
      argumentError(`${option} must be a valid YYYY-MM-DD date`);
    }
  }
  if (options.since > options.until) {
    argumentError("--start-date must not be after --end-date");
  }

  options.secretName ||= `github/${options.org}/audit`;
  if (!options.output) {
    const timestamp = new Date().toISOString().replaceAll(":", "-");
    options.output = path.join(
      os.homedir(),
      "Codex",
      "github-user-activity",
      options.org,
      options.user,
      timestamp,
    );
  }
  options.output = path.resolve(options.output);
  return options;
}

class GitHubApiError extends Error {
  constructor(status, url, message) {
    super(`GitHub API ${status} for ${url.pathname}: ${message}`);
    this.status = status;
    this.url = url.toString();
  }
}

function nextLink(linkHeader) {
  if (!linkHeader) return "";
  for (const part of linkHeader.split(",")) {
    const match = part.match(/<([^>]+)>;\s*rel="([^"]+)"/);
    if (match?.[2] === "next") return match[1];
  }
  return "";
}

function githubClient(token) {
  const minimumRequestIntervalMs = 2500;
  let lastRequestStartedAt = 0;

  function wait(milliseconds) {
    return new Promise((resolve) => { setTimeout(resolve, milliseconds); });
  }

  async function request(urlInput) {
    const url = new URL(urlInput, "https://api.github.com");
    for (let attempt = 0; attempt < 6; attempt += 1) {
      const intervalRemaining = minimumRequestIntervalMs - (Date.now() - lastRequestStartedAt);
      if (intervalRemaining > 0) await wait(intervalRemaining);
      lastRequestStartedAt = Date.now();

      const response = await fetch(url, {
        headers: {
          Accept: "application/vnd.github+json",
          Authorization: `Bearer ${token}`,
          "User-Agent": "ci-infra-github-user-activity-collector",
          "X-GitHub-Api-Version": "2022-11-28",
        },
      });
      const text = await response.text();
      let data = null;
      if (text) {
        try {
          data = JSON.parse(text);
        } catch {
          throw new GitHubApiError(response.status, url, "response was not valid JSON");
        }
      }
      if (response.ok) {
        return { data, next: nextLink(response.headers.get("link")) };
      }

      const message = typeof data?.message === "string" ? data.message : response.statusText;
      const retryable = [403, 429].includes(response.status) && (
        /rate limit/i.test(message) || response.headers.has("retry-after")
      );
      if (!retryable) {
        throw new GitHubApiError(response.status, url, message);
      }
      if (attempt === 5) {
        throw new GitHubApiError(
          429,
          url,
          `rate limit retry limit exhausted: ${message}`,
        );
      }

      const retryAfter = Number(response.headers.get("retry-after"));
      const delaySeconds = Number.isFinite(retryAfter) && retryAfter > 0
        ? Math.min(retryAfter, 300)
        : Math.min(60 * (2 ** attempt), 300);
      process.stderr.write(
        `RATE LIMIT: ${url.pathname}; waiting ${delaySeconds}s before retry ${attempt + 2}/6\n`,
      );
      await wait(delaySeconds * 1000);
    }
    throw new GitHubApiError(429, url, "retry limit exhausted");
  }

  async function paginatedArray(urlInput, maximumPages = 100) {
    const items = [];
    let url = new URL(urlInput, "https://api.github.com").toString();
    let pages = 0;
    while (url && pages < maximumPages) {
      const response = await request(url);
      if (!Array.isArray(response.data)) {
        throw new Error(`expected an array from ${new URL(url).pathname}`);
      }
      items.push(...response.data);
      url = response.next;
      pages += 1;
    }
    return { items, pages, truncated: Boolean(url) };
  }

  async function search(endpoint, query) {
    const base = new URL(endpoint, "https://api.github.com");
    base.searchParams.set("q", query);
    base.searchParams.set("per_page", "100");
    const items = [];
    let url = base.toString();
    let totalCount = 0;
    let incompleteResults = false;
    let pages = 0;
    while (url && pages < 10) {
      const response = await request(url);
      if (!Array.isArray(response.data?.items)) {
        throw new Error(`expected search results from ${new URL(url).pathname}`);
      }
      totalCount = response.data.total_count ?? totalCount;
      incompleteResults ||= Boolean(response.data.incomplete_results);
      items.push(...response.data.items);
      url = response.next;
      pages += 1;
    }
    return {
      query,
      total_count: totalCount,
      incomplete_results: incompleteResults,
      collected_count: items.length,
      truncated: Boolean(url) || totalCount > items.length,
      items,
    };
  }

  return { request, paginatedArray, search };
}

async function writePrivate(filePath, value) {
  const contents = typeof value === "string" ? value : `${JSON.stringify(value, null, 2)}\n`;
  await writeFile(filePath, contents, { mode: 0o600 });
  await chmod(filePath, 0o600);
}

async function readExistingJson(filePath) {
  try {
    return JSON.parse(await readFile(filePath, "utf8"));
  } catch (error) {
    if (error.code === "ENOENT") return null;
    if (error instanceof SyntaxError) {
      throw new Error(`existing snapshot file is invalid JSON: ${filePath}`);
    }
    throw error;
  }
}

async function collectOrReuse(outputDirectory, fileName, label, collector) {
  const filePath = path.join(outputDirectory, fileName);
  const existing = await readExistingJson(filePath);
  if (existing !== null) {
    process.stderr.write(`REUSE ${label}: ${fileName}\n`);
    return existing;
  }
  process.stderr.write(`COLLECT ${label}\n`);
  const value = await collector();
  await writePrivate(filePath, value);
  return value;
}

const SNAPSHOT_METADATA_VERSION = 1;

async function ensureSnapshotMetadata(options) {
  await mkdir(options.output, { recursive: true, mode: 0o700 });
  await chmod(options.output, 0o700);

  const metadataPath = path.join(options.output, "snapshot-metadata.json");
  const existing = await readExistingJson(metadataPath);
  if (existing === null) {
    const entries = await readdir(options.output);
    if (entries.length > 0) {
      throw new Error(
        `refusing to reuse output directory without snapshot metadata: ${options.output}; use an empty directory or resume a directory containing snapshot-metadata.json`,
      );
    }

    const metadata = {
      version: SNAPSHOT_METADATA_VERSION,
      organization: options.org,
      user: options.user,
      evidence_window: { since: options.since, until: options.until },
    };
    await writePrivate(metadataPath, metadata);
    return metadata;
  }

  const expected = {
    version: SNAPSHOT_METADATA_VERSION,
    organization: options.org,
    user: options.user,
    evidence_window: { since: options.since, until: options.until },
  };
  const matchesScope = existing.version === expected.version
    && existing.organization === expected.organization
    && existing.user === expected.user
    && existing.evidence_window?.since === expected.evidence_window.since
    && existing.evidence_window?.until === expected.evidence_window.until;
  if (!matchesScope) {
    throw new Error(
      `output directory belongs to a different snapshot; expected ${JSON.stringify(expected)}, found ${JSON.stringify(existing)}; use a new --output directory`,
    );
  }
  return existing;
}

function withinWindow(timestamp, options) {
  if (!timestamp) return false;
  const date = timestamp.slice(0, 10);
  return date >= options.since && date <= options.until;
}

async function main() {
  const options = parseArguments(process.argv.slice(2));
  if (!options) return;

  await ensureSnapshotMetadata(options);

  let githubToken = "";
  try {
    githubToken = readAuditToken(options.secretName);
    const github = githubClient(githubToken);

    process.stderr.write(`OUTPUT: ${options.output}\n`);

    const profile = await collectOrReuse(
      options.output,
      "profile.json",
      `profile: ${options.user}`,
      async () => (await github.request(`/users/${encodeURIComponent(options.user)}`)).data,
    );

    const dateRange = `${options.since}..${options.until}`;
    const authoredPullRequests = await collectOrReuse(
      options.output,
      "authored-pull-requests.json",
      "authored pull requests",
      async () => github.search(
        "/search/issues",
        `org:${options.org} author:${options.user} is:pull-request created:${dateRange}`,
      ),
    );

    const authoredIssues = await collectOrReuse(
      options.output,
      "authored-issues.json",
      "authored issues",
      async () => github.search(
        "/search/issues",
        `org:${options.org} author:${options.user} is:issue created:${dateRange}`,
      ),
    );

    const commits = await collectOrReuse(
      options.output,
      "commits.json",
      "commits",
      async () => github.search(
        "/search/commits",
        `org:${options.org} author:${options.user} author-date:${dateRange}`,
      ),
    );

    const commentedItems = await collectOrReuse(
      options.output,
      "commented-items.json",
      "commented issues and pull requests",
      async () => {
        const issues = await github.search(
          "/search/issues",
          `org:${options.org} commenter:${options.user} is:issue updated:${dateRange}`,
        );
        const pullRequests = await github.search(
          "/search/issues",
          `org:${options.org} commenter:${options.user} is:pull-request updated:${dateRange}`,
        );
        return {
          issues,
          pull_requests: pullRequests,
          collected_count: issues.items.length + pullRequests.items.length,
        };
      },
    );

    const reviewedPullRequests = await collectOrReuse(
      options.output,
      "reviewed-pull-requests.json",
      "reviewed pull requests",
      async () => github.search(
        "/search/issues",
        `org:${options.org} reviewed-by:${options.user} is:pull-request updated:${dateRange}`,
      ),
    );

    const publicEvents = await collectOrReuse(
      options.output,
      "public-events.json",
      "recent public events",
      async () => {
        const response = await github.paginatedArray(
          `/users/${encodeURIComponent(options.user)}/events/public?per_page=100`,
          3,
        );
        return {
          coverage_note: "GitHub exposes at most 300 public events from the past 30 days.",
          pages: response.pages,
          truncated: response.truncated,
          items: response.items.filter((event) => (
            event.repo?.name?.startsWith(`${options.org}/`)
              && withinWindow(event.created_at, options)
          )),
        };
      },
    );

    let auditLogStatus = "complete";
    const existingAuditLog = await readExistingJson(path.join(options.output, "audit-log.json"));
    const reusableAuditLog = existingAuditLog !== null
      && existingAuditLog.status !== "unavailable";
    let auditLog = reusableAuditLog ? existingAuditLog : null;
    if (reusableAuditLog) {
      process.stderr.write("REUSE organization audit log: audit-log.json\n");
    } else {
      if (existingAuditLog?.status === "unavailable") {
        process.stderr.write("RETRY organization audit log after prior unavailable result\n");
      }
      process.stderr.write("COLLECT organization audit log (when authorized)\n");
      try {
        const auditUrl = new URL(
          `/orgs/${encodeURIComponent(options.org)}/audit-log`,
          "https://api.github.com",
        );
        auditUrl.searchParams.set(
          "phrase",
          `actor:${options.user} created:${dateRange}`,
        );
        auditUrl.searchParams.set("include", "all");
        auditUrl.searchParams.set("order", "asc");
        auditUrl.searchParams.set("per_page", "100");
        const response = await github.paginatedArray(auditUrl, 100);
        auditLog = {
          pages: response.pages,
          truncated: response.truncated,
          items: response.items,
        };
      } catch (error) {
        if (!(error instanceof GitHubApiError) || ![403, 404].includes(error.status)) throw error;
        auditLogStatus = "unavailable";
        auditLog = {
          status: "unavailable",
          reason: error.message,
          requirement: "Organization owner plus Organization Administration read permission",
          items: [],
        };
      }
      await writePrivate(path.join(options.output, "audit-log.json"), auditLog);
    }

    const summary = {
      collected_at: new Date().toISOString(),
      organization: options.org,
      user: options.user,
      evidence_window: { since: options.since, until: options.until },
      output_directory: options.output,
      audit_log_status: auditLogStatus,
      counts: {
        audit_log_events: auditLog.items.length,
        authored_pull_requests: authoredPullRequests.items.length,
        authored_issues: authoredIssues.items.length,
        commits: commits.items.length,
        commented_items: commentedItems.collected_count,
        reviewed_pull_requests: reviewedPullRequests.items.length,
        recent_public_events: publicEvents.items.length,
      },
      limitations: [
        "Search API result sets are capped at 1,000 items per query.",
        "Public event timelines contain at most 300 events from the past 30 days.",
        "Commented/reviewed searches identify matching threads, not every individual comment body.",
        "Audit-log coverage requires organization-owner access and Organization Administration read.",
      ],
    };
    await writePrivate(path.join(options.output, "summary.json"), summary);
    process.stderr.write(`${JSON.stringify(summary.counts)}\n`);
    process.stderr.write(`FINISHED: ${options.output}\n`);
  } finally {
    githubToken = "";
  }
}

main().catch((error) => {
  if (error.isArgumentError) {
    process.stderr.write(`ERROR: ${error.message}\n`);
    process.exitCode = 2;
  } else {
    process.stderr.write(`ERROR: ${error.message}\n`);
    process.exitCode = 1;
  }
});
