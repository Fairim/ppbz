import { createApp, h } from '../vendor/vue.esm-browser.prod.js';
import { getSession } from './auth.js';
import LoginForm from './components/LoginForm.js';

const returnToChat = () => location.replace('/');
createApp({ render: () => h(LoginForm, { onSignedIn: returnToChat }) }).mount('#login');
getSession().then(({ email, user }) => {
  if (email || user) returnToChat();
}).catch(() => {});
