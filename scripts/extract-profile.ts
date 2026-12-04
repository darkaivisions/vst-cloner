// Writes what dsp/neural/train.py reads, for experiments: node scripts/extract-profile.ts <profile> <dir>
import { readProfile } from "@vst-cloner/profile";
import { extractForTraining } from "../clone/src/neural/train.ts";

const [file, dir] = process.argv.slice(2);
if (!file || !dir) throw new Error("usage: extract-profile.ts <profile> <dir>");
await extractForTraining(await readProfile(file), dir);
