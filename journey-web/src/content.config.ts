import { defineCollection, z } from "astro:content";
import { glob } from "astro/loaders";

// One markdown entry per iteration, written by journey_synth into
// src/content/iters/epoch-{E}-iter-{NNNN}.md (already redacted; dates
// pre-formatted in Python). The build generates a page for EVERY iter across
// EVERY epoch from this collection - no runtime fetch, no hardcoded list.
const iters = defineCollection({
  loader: glob({ pattern: "*.md", base: "./src/content/iters" }),
  schema: z.object({
    iter: z.number(),
    epoch: z.number(),
    slug: z.string(),
    module: z.string().nullable(),
    outcome: z.string().nullable(),
    startedAtIso: z.string().optional().default(""),
    startedAtDisplay: z.string().optional().default(""),
    endedAtIso: z.string().optional().default(""),
    endedAtDisplay: z.string().optional().default(""),
    wallDisplay: z.string().optional().default(""),
    qwenTokens: z.number().optional().default(0),
    codexCalls: z.number().optional().default(0),
    codexTokens: z.number().optional().default(0),
    wedges: z.number().optional().default(0),
    revisionCount: z.number().optional().default(0),
    files: z.number().optional().default(0),
    privacy: z.string().optional().default("redacted"),
    generatedIso: z.string().optional().default(""),
  }),
});

export const collections = { iters };
