// A sheet: groups of terms with their explanations, which a page shows in place of a picture. A group has a title,
// optional notes and its terms. A note is one line with an optional label.
import { schema } from '@openbooknetwork/kitap';

const { z } = schema;

export const Sheet = z.array(z.object({
  title: z.string(),
  notes: z.array(z.object({ label: z.string().optional(), text: z.string() }).strict()).min(1).optional(),
  items: z.array(z.object({ term: z.string(), text: z.string() }).strict()).min(1),
}).strict()).min(1);
