// The flow engine: pictures of winslow, drawn from data that the trace scripts record from the real code. A story
// picks its scene in story.yaml (flow: { scene: graph }), and each scene reads its own file from the story folder:
// the lifecycle scene reads the runs of one task, the graph scene reads resolved dependency graphs.
import fs from 'fs';
import path from 'path';
import { schema } from '@openbooknetwork/kitap';
import lifecycle from './flow/lifecycle.mjs';
import graph from './flow/graph.mjs';

const { z } = schema;
const SCENES = { lifecycle, graph };
const StoryFlow = z.object({ scene: z.enum(Object.keys(SCENES)).default('lifecycle') }).strict();

function readStory(story, ctx) {
  const scene = story.flow?.scene ?? 'lifecycle', S = SCENES[scene], file = path.join(ctx.root, ctx.where, S.file);
  if (!fs.existsSync(file)) ctx.fail(ctx.rel(file), `the traced data is missing, write it from the root of the winslow repository: ${S.trace}`);
  return { scene, ...S.read(file, ctx) };
}

const linksTo = places => ({
  has: id => places.includes(id),
  attr: id => ` data-ref="${id}"`,
  missing: (name, id) => `[${name}](@${id}) points at "${id}", and the places of this picture are ${places.join(', ')}`,
});

function readPage(fields, info, ctx) {
  const S = SCENES[ctx.state.scene];
  return { data: S.page(fields, info, ctx), links: linksTo(S.places(ctx.state)) };
}

export default {
  id: 'flow',
  // Each scene checks the page fields of its own story.
  schemas: { story: StoryFlow, page: z.object({}).passthrough() },
  ui: new URL('./flow/i18n/', import.meta.url),
  client: { script: new URL('./flow/client.js', import.meta.url), styles: new URL('./flow/client.css', import.meta.url) },
  read: { story: readStory, page: readPage, finish: () => ({ images: [], folders: [] }) },
  bundle: content => ({
    data: { scene: content.state.scene, ...SCENES[content.state.scene].bundle(content.state) },
    families: {},
    credits: [SCENES[content.state.scene].credit(content.state)],
  }),
};
