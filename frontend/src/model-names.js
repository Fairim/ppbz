// Впишите своё общее название модели между кавычками.
export const MODEL_DISPLAY_NAME = '';

// Если у разных моделей должны быть разные названия, укажите их здесь.
// Такие названия имеют приоритет над общим названием выше.
export const MODEL_DISPLAY_NAMES = {
  // 'qwen2.5:7b-instruct': 'Ваше название',
};

export function modelLabel(model) {
  if (!model) return '';
  return MODEL_DISPLAY_NAMES[model] || MODEL_DISPLAY_NAME || model;
}
