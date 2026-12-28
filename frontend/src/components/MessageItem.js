import { render } from './MessageItem.render.js';
import { answerFigures, openFigure } from '../figures.js';
import { renderAnswer } from '../markdown.js';
import { toolLabel } from '../tool-label.js';
import { modelLabel } from '../model-names.js';

export default {
  name: 'MessageItem',
  props: {
    message: { type: Object, required: true },
    selected: Boolean,
  },
  emits: ['cite', 'select'],
  computed: {
    modelName() {
      return modelLabel(this.message.model);
    },
    html() {
      const known = new Set((this.message.sources ?? []).map((s) => s.n));
      return renderAnswer(this.message.content, known);
    },
    figures() {
      return this.message.pending ? [] : answerFigures(this.message.sources, this.message.doc_id);
    },
    hasSources() {
      return (this.message.sources ?? []).length > 0;
    },
  },
  methods: {
    toolLabel,
    openFigure,
    onClick(event) {
      const cite = event.target.closest('.cite');
      if (cite) this.$emit('cite', Number(cite.dataset.n));
    },
  },
  render,
};
