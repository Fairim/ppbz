export async function accountRequest(path, data, method) {
  const options = { credentials: 'same-origin' };
  if (data !== undefined) {
    options.method = method || 'POST';
    options.headers = { 'Content-Type': 'application/json' };
    options.body = JSON.stringify(data);
  }
  if (method) options.method = method;
  const response = await fetch('/api/v1/' + path, options);
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(typeof result.detail === 'string' ? result.detail : 'Не удалось выполнить запрос.');
    error.status = response.status;
    throw error;
  }
  return result;
}

export const getSession = () => accountRequest('auth/session');
export const startLogin = (email) => accountRequest('auth/start', { email });
export const verifyLogin = (challenge, code) => accountRequest('auth/verify', { challenge, code });
export const logout = () => accountRequest('auth/logout', {});
export const login = (username, password) => accountRequest('auth/login', { username, password });
export const changePassword = (current_password, new_password) => accountRequest('auth/password', { current_password, new_password });
export const listUsers = () => accountRequest('admin/users');
export const createUser = (username, password) => accountRequest('admin/users', { username, ...(password ? { password } : {}) });
export const resetPassword = (id) => accountRequest(`admin/users/${id}/password`, {});
export const deleteUser = (id) => accountRequest(`admin/users/${id}`, undefined, 'DELETE');
