package rag

import (
	"archive/zip"
	"bytes"
	"compress/flate"
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/hmac"
	"crypto/pbkdf2"
	"crypto/rand"
	"crypto/sha1"
	"crypto/sha256"
	"crypto/tls"
	"database/sql"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/big"
	"mime"
	"net"
	"net/mail"
	"net/smtp"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	_ "github.com/mattn/go-sqlite3"
)

const accountCookie = "rag_account_session"
const emailCookie = "rag_session"
const sessionTTL = 43200

type apiError struct {
	status int
	detail string
}

func (e *apiError) Error() string          { return e.detail }
func fail(status int, detail string) error { return &apiError{status, detail} }

var invalidIdentity = errors.New("invalid identity")

type User struct {
	ID       int64  `json:"id"`
	Username string `json:"username"`
	Role     string `json:"role"`
	Created  int64  `json:"created_at"`
	encoded  string
}
type Auth struct {
	cfg                   Config
	users, emails, tokens *sql.DB
	key                   []byte
	dummy                 string
}

func openDB(path, schema string) (*sql.DB, error) {
	db, err := sql.Open("sqlite3", path+"?_busy_timeout=10000&_foreign_keys=on&_txlock=immediate")
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	if _, err = db.Exec(schema); err != nil {
		db.Close()
		return nil, err
	}
	return db, nil
}
func NewAuth(cfg Config) (*Auth, error) {
	dir := cfg.Dir("security")
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	a := &Auth{cfg: cfg}
	var err error
	if cfg.FIOKey != "" {
		a.key, err = base64.URLEncoding.DecodeString(cfg.FIOKey)
		if err != nil {
			a.key, err = base64.StdEncoding.DecodeString(cfg.FIOKey)
		}
		if err != nil || len(a.key) != 32 {
			return nil, errors.New("invalid RAG_FIO_ENCRYPTION_KEY")
		}
	}
	if cfg.FIOTTL > 3600 {
		return nil, errors.New("invalid RAG_FIO_TOKEN_TTL_SECONDS")
	}
	a.users, err = openDB(filepath.Join(dir, "users.sqlite3"), `CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT NOT NULL UNIQUE,password_hash TEXT NOT NULL,role TEXT NOT NULL CHECK(role IN ('admin','user')),created_at INTEGER NOT NULL); CREATE TABLE IF NOT EXISTS account_sessions(digest TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,expires INTEGER NOT NULL); CREATE INDEX IF NOT EXISTS sessions_user ON account_sessions(user_id); CREATE TABLE IF NOT EXISTS login_attempts(bucket TEXT NOT NULL,sent_at INTEGER NOT NULL); CREATE INDEX IF NOT EXISTS attempts_bucket ON login_attempts(bucket,sent_at);`)
	if err != nil {
		return nil, err
	}
	a.emails, err = openDB(filepath.Join(dir, "email_auth.sqlite3"), `CREATE TABLE IF NOT EXISTS challenges(id TEXT PRIMARY KEY,email TEXT NOT NULL,digest TEXT NOT NULL,sent_at INTEGER NOT NULL,attempts INTEGER NOT NULL DEFAULT 0); CREATE TABLE IF NOT EXISTS sessions(digest TEXT PRIMARY KEY,email TEXT NOT NULL,expires INTEGER NOT NULL);`)
	if err != nil {
		a.Close()
		return nil, err
	}
	a.tokens, err = openDB(filepath.Join(dir, "fio_tokens.sqlite3"), `CREATE TABLE IF NOT EXISTS used_tokens(fingerprint TEXT PRIMARY KEY,expires_at INTEGER NOT NULL);`)
	if err != nil {
		a.Close()
		return nil, err
	}
	a.dummy = hashPassword(randomToken(32))
	if cfg.AdminPassword != "" {
		if _, err = a.Bootstrap(cfg.AdminUser, cfg.AdminPassword); err != nil {
			a.Close()
			return nil, err
		}
	}
	return a, nil
}
func (a *Auth) Close() {
	for _, db := range []*sql.DB{a.users, a.emails, a.tokens} {
		if db != nil {
			db.Close()
		}
	}
}
func randomToken(size int) string {
	raw := make([]byte, size)
	if _, err := rand.Read(raw); err != nil {
		panic(err)
	}
	return base64.RawURLEncoding.EncodeToString(raw)
}
func hashPassword(password string) string {
	salt := make([]byte, 16)
	if _, err := rand.Read(salt); err != nil {
		panic(err)
	}
	digest, _ := pbkdf2.Key(sha256.New, password, salt, 600000, 32)
	return fmt.Sprintf("pbkdf2_sha256$600000$%x$%x", salt, digest)
}
func checkPassword(password, encoded string) bool {
	parts := strings.Split(encoded, "$")
	if len(parts) != 4 || parts[0] != "pbkdf2_sha256" {
		return false
	}
	rounds, err := strconv.Atoi(parts[1])
	if err != nil || rounds < 1 || rounds > 2000000 {
		return false
	}
	salt, e := hex.DecodeString(parts[2])
	if e != nil {
		return false
	}
	digest, err := pbkdf2.Key(sha256.New, password, salt, rounds, 32)
	return err == nil && hmac.Equal([]byte(hex.EncodeToString(digest)), []byte(parts[3]))
}

var usernamePattern = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{2,63}$`)

func username(s string) (string, error) {
	s = strings.ToLower(strings.TrimSpace(s))
	if !usernamePattern.MatchString(s) {
		return "", fail(400, "Логин: 3–64 символа, латинские буквы, цифры, точка, дефис или подчёркивание.")
	}
	return s, nil
}
func passwordOK(s string) error {
	if n := utf8.RuneCountInString(s); n < 12 || n > 128 || strings.TrimSpace(s) == "" {
		return fail(400, "Пароль должен содержать от 12 до 128 символов.")
	}
	return nil
}
func tokenDigest(token string) string { return sha([]byte(token)) }
func nowUnix() int64                  { return time.Now().Unix() }
func transact(db *sql.DB, fn func(*sql.Tx) error) error {
	tx, err := db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if err = fn(tx); err != nil {
		return err
	}
	return tx.Commit()
}

type scanner interface{ Scan(...any) error }

func scanUser(row scanner) (User, error) {
	var u User
	err := row.Scan(&u.ID, &u.Username, &u.encoded, &u.Role, &u.Created)
	return u, err
}
func (a *Auth) Bootstrap(name, pass string) (bool, error) {
	name, err := username(name)
	if err != nil {
		return false, err
	}
	if err = passwordOK(pass); err != nil {
		return false, err
	}
	encoded := hashPassword(pass)
	created := false
	err = transact(a.users, func(tx *sql.Tx) error {
		var count int
		if err := tx.QueryRow("SELECT count(*) FROM users WHERE role='admin'").Scan(&count); err != nil {
			return err
		}
		if count > 0 {
			return nil
		}
		_, err := tx.Exec("INSERT INTO users(username,password_hash,role,created_at) VALUES (?,?,'admin',?)", name, encoded, nowUnix())
		created = err == nil
		return err
	})
	return created, err
}
func (a *Auth) attempt(identity, ip string) error {
	return transact(a.users, func(tx *sql.Tx) error {
		now := nowUnix()
		if _, err := tx.Exec("DELETE FROM login_attempts WHERE sent_at<=?", now-900); err != nil {
			return err
		}
		buckets := []string{"identity:" + identity, "ip:" + tokenDigest(ip)}
		for i, b := range buckets {
			var n int
			if err := tx.QueryRow("SELECT count(*) FROM login_attempts WHERE bucket=?", b).Scan(&n); err != nil {
				return err
			}
			if n >= []int{10, 50}[i] {
				return fail(429, "Слишком много попыток. Повторите через 15 минут.")
			}
			if _, err := tx.Exec("INSERT INTO login_attempts VALUES (?,?)", b, now); err != nil {
				return err
			}
		}
		return nil
	})
}
func issueAccount(tx *sql.Tx, id int64) (string, error) {
	now := nowUnix()
	if _, err := tx.Exec("DELETE FROM account_sessions WHERE expires<=?", now); err != nil {
		return "", err
	}
	token := randomToken(32)
	_, err := tx.Exec("INSERT INTO account_sessions VALUES (?,?,?)", tokenDigest(token), id, now+sessionTTL)
	return token, err
}
func requireUser(tx *sql.Tx, token string, admin bool) (User, error) {
	u, err := scanUser(tx.QueryRow(`SELECT users.* FROM users JOIN account_sessions ON users.id=account_sessions.user_id WHERE digest=? AND expires>?`, tokenDigest(token), nowUnix()))
	if errors.Is(err, sql.ErrNoRows) {
		return u, fail(401, "Войдите по логину и паролю.")
	}
	if err != nil {
		return u, err
	}
	if admin && u.Role != "admin" {
		return u, fail(403, "Доступно только администратору.")
	}
	return u, nil
}
func (a *Auth) SessionUser(token string) (*User, error) {
	if token == "" || len(token) > 128 {
		return nil, nil
	}
	var user *User
	err := transact(a.users, func(tx *sql.Tx) error {
		u, err := requireUser(tx, token, false)
		var authErr *apiError
		if errors.As(err, &authErr) && authErr.status == 401 {
			return nil
		}
		if err == nil {
			user = &u
		}
		return err
	})
	return user, err
}
func (a *Auth) Login(name, pass, ip, previous string) (User, string, error) {
	var u User
	var token string
	name = strings.ToLower(strings.TrimSpace(name))
	if err := a.attempt("login:"+name, ip); err != nil {
		return u, "", err
	}
	err := transact(a.users, func(tx *sql.Tx) error {
		var err error
		u, err = scanUser(tx.QueryRow("SELECT * FROM users WHERE username=?", name))
		encoded := u.encoded
		if errors.Is(err, sql.ErrNoRows) {
			encoded = a.dummy
		} else if err != nil {
			return err
		}
		valid := checkPassword(pass, encoded)
		if !valid || u.ID == 0 {
			return fail(401, "Неверный логин или пароль.")
		}
		if _, err := tx.Exec("DELETE FROM account_sessions WHERE digest=?", tokenDigest(previous)); err != nil {
			return err
		}
		token, err = issueAccount(tx, u.ID)
		return err
	})
	return u, token, err
}
func (a *Auth) LogoutAccount(token string) error {
	if token == "" {
		return nil
	}
	_, err := a.users.Exec("DELETE FROM account_sessions WHERE digest=?", tokenDigest(token))
	return err
}
func (a *Auth) ListUsers(token string) ([]User, error) {
	users := []User{}
	err := transact(a.users, func(tx *sql.Tx) error {
		if _, err := requireUser(tx, token, true); err != nil {
			return err
		}
		rows, err := tx.Query("SELECT * FROM users ORDER BY id")
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			u, err := scanUser(rows)
			if err != nil {
				return err
			}
			users = append(users, u)
		}
		return rows.Err()
	})
	return users, err
}
func (a *Auth) CreateUser(token, name string, pass *string) (M, error) {
	name, err := username(name)
	if err != nil {
		return nil, err
	}
	password := randomToken(18)
	if pass != nil {
		password = *pass
	}
	if err = passwordOK(password); err != nil {
		return nil, err
	}
	encoded := hashPassword(password)
	var u User
	err = transact(a.users, func(tx *sql.Tx) error {
		if _, err := requireUser(tx, token, true); err != nil {
			return err
		}
		var id int64
		e := tx.QueryRow("SELECT id FROM users WHERE username=?", name).Scan(&id)
		if e == nil {
			return fail(409, "Этот логин уже занят.")
		}
		if !errors.Is(e, sql.ErrNoRows) {
			return e
		}
		res, e := tx.Exec("INSERT INTO users(username,password_hash,role,created_at) VALUES (?,?,'user',?)", name, encoded, nowUnix())
		if e != nil {
			return e
		}
		id, e = res.LastInsertId()
		if e != nil {
			return e
		}
		u, e = scanUser(tx.QueryRow("SELECT * FROM users WHERE id=?", id))
		return e
	})
	return M{"user": u, "password": password}, err
}
func (a *Auth) ManageUser(token string, id int64, deleteUser bool) (M, error) {
	password := randomToken(18)
	var u User
	err := transact(a.users, func(tx *sql.Tx) error {
		if _, err := requireUser(tx, token, true); err != nil {
			return err
		}
		var err error
		u, err = scanUser(tx.QueryRow("SELECT * FROM users WHERE id=?", id))
		if errors.Is(err, sql.ErrNoRows) {
			return fail(404, "Пользователь не найден.")
		}
		if err != nil {
			return err
		}
		if u.Role == "admin" {
			return fail(400, "Пароль администратора меняется в его личном кабинете. Удаление администратора запрещено.")
		}
		if deleteUser {
			_, err = tx.Exec("DELETE FROM users WHERE id=?", id)
			return err
		}
		if _, err = tx.Exec("UPDATE users SET password_hash=? WHERE id=?", hashPassword(password), id); err != nil {
			return err
		}
		_, err = tx.Exec("DELETE FROM account_sessions WHERE user_id=?", id)
		return err
	})
	if deleteUser {
		return M{"deleted": true}, err
	}
	return M{"user": u, "password": password}, err
}
func (a *Auth) ChangePassword(token, current, newPass, ip string) (User, string, error) {
	var u User
	var newToken string
	if err := passwordOK(newPass); err != nil {
		return u, "", err
	}
	if hmac.Equal([]byte(current), []byte(newPass)) {
		return u, "", fail(400, "Новый пароль должен отличаться от текущего.")
	}
	user, err := a.SessionUser(token)
	if err != nil {
		return u, "", err
	}
	if user == nil {
		return u, "", fail(401, "Сессия завершена. Войдите снова.")
	}
	if err = a.attempt(fmt.Sprintf("change:%d", user.ID), ip); err != nil {
		return u, "", err
	}
	err = transact(a.users, func(tx *sql.Tx) error {
		var err error
		u, err = requireUser(tx, token, false)
		if err != nil {
			return err
		}
		if !checkPassword(current, u.encoded) {
			return fail(401, "Текущий пароль неверен.")
		}
		if _, err = tx.Exec("UPDATE users SET password_hash=? WHERE id=?", hashPassword(newPass), u.ID); err != nil {
			return err
		}
		if _, err = tx.Exec("DELETE FROM account_sessions WHERE user_id=?", u.ID); err != nil {
			return err
		}
		newToken, err = issueAccount(tx, u.ID)
		return err
	})
	return u, newToken, err
}
func (a *Auth) EmailEnabled() bool {
	return a.cfg.SMTPHost != "" && a.cfg.SMTPFrom != "" && len(a.cfg.CodeSecret) >= 32
}
func (a *Auth) codeHash(challenge, code string) string {
	mac := hmac.New(sha256.New, []byte(a.cfg.CodeSecret))
	mac.Write([]byte(challenge + ":" + code))
	return hex.EncodeToString(mac.Sum(nil))
}
func (a *Auth) EmailStart(address string) (string, error) {
	if !a.EmailEnabled() {
		return "", fail(503, "Вход по почте пока не настроен.")
	}
	address = strings.ToLower(strings.TrimSpace(address))
	parsed, err := mail.ParseAddress(address)
	domain := ""
	if _, d, ok := strings.Cut(address, "@"); ok {
		domain = d
	}
	valid := false
	for _, d := range a.cfg.EmailDomains {
		if strings.EqualFold(strings.TrimSpace(d), domain) {
			valid = true
		}
	}
	if err != nil || parsed.Address != address || !valid || len(address) > 254 {
		return "", fail(400, "Введите адрес Outlook или разрешённой рабочей почты.")
	}
	challenge := randomToken(32)
	n, err := rand.Int(rand.Reader, big.NewInt(1000000))
	if err != nil {
		return "", err
	}
	code := fmt.Sprintf("%06d", n.Int64())
	now := nowUnix()
	err = transact(a.emails, func(tx *sql.Tx) error {
		if _, err := tx.Exec("DELETE FROM challenges WHERE sent_at<=?", now-3600); err != nil {
			return err
		}
		var total, recent int
		if err := tx.QueryRow("SELECT count(*) FROM challenges").Scan(&total); err != nil {
			return err
		}
		if err := tx.QueryRow("SELECT count(*) FROM challenges WHERE email=? AND sent_at>?", address, now-60).Scan(&recent); err != nil {
			return err
		}
		if total >= 60 || recent > 0 {
			return fail(429, "Слишком много запросов. Попробуйте позже.")
		}
		if _, err := tx.Exec("UPDATE challenges SET attempts=5 WHERE email=?", address); err != nil {
			return err
		}
		_, err := tx.Exec("INSERT INTO challenges VALUES (?,?,?,?,0)", challenge, address, a.codeHash(challenge, code), now)
		return err
	})
	if err != nil {
		return "", err
	}
	if err = a.sendCode(address, code); err != nil {
		a.emails.Exec("UPDATE challenges SET attempts=5 WHERE id=?", challenge)
		return "", fail(503, "Не удалось отправить код. Попробуйте позже.")
	}
	return challenge, nil
}
func (a *Auth) sendCode(address, code string) error {
	host := a.cfg.SMTPHost
	target := net.JoinHostPort(host, strconv.Itoa(a.cfg.SMTPPort))
	tlsConfig := &tls.Config{ServerName: host, MinVersion: tls.VersionTLS12}
	dialer := &net.Dialer{Timeout: 10 * time.Second}
	var conn net.Conn
	var err error
	if a.cfg.SMTPImplicitTLS {
		conn, err = tls.DialWithDialer(dialer, "tcp", target, tlsConfig)
	} else {
		conn, err = dialer.Dial("tcp", target)
	}
	if err != nil {
		return err
	}
	defer conn.Close()
	conn.SetDeadline(time.Now().Add(15 * time.Second))
	client, err := smtp.NewClient(conn, host)
	if err != nil {
		return err
	}
	defer client.Close()
	if !a.cfg.SMTPImplicitTLS {
		if err = client.StartTLS(tlsConfig); err != nil {
			return err
		}
	}
	if a.cfg.SMTPUser != "" {
		supported, mechanisms := client.Extension("AUTH")
		if !supported {
			return errors.New("SMTP server does not support AUTH")
		}
		var auth smtp.Auth
		switch {
		case strings.Contains(mechanisms, "PLAIN"):
			auth = smtp.PlainAuth("", a.cfg.SMTPUser, a.cfg.SMTPPassword, host)
		case strings.Contains(mechanisms, "LOGIN"):
			auth = loginSMTPAuth{a.cfg.SMTPUser, a.cfg.SMTPPassword}
		case strings.Contains(mechanisms, "CRAM-MD5"):
			auth = smtp.CRAMMD5Auth(a.cfg.SMTPUser, a.cfg.SMTPPassword)
		default:
			return errors.New("SMTP authentication mechanism unsupported")
		}
		if err = client.Auth(auth); err != nil {
			return err
		}
	}
	sender, err := mail.ParseAddress(a.cfg.SMTPFrom)
	if err != nil {
		return err
	}
	if err = client.Mail(sender.Address); err != nil {
		return err
	}
	if err = client.Rcpt(address); err != nil {
		return err
	}
	w, err := client.Data()
	if err != nil {
		return err
	}
	msg := fmt.Sprintf("From: %s\r\nTo: %s\r\nSubject: %s\r\nMIME-Version: 1.0\r\nContent-Type: text/plain; charset=UTF-8\r\nContent-Transfer-Encoding: base64\r\n\r\n%s\r\n", sender.String(), address, mime.BEncoding.Encode("UTF-8", "Код входа в чат документов"), base64.StdEncoding.EncodeToString([]byte("Код для входа: "+code+"\n\nКод действует 10 минут.")))
	if _, err = io.WriteString(w, msg); err != nil {
		return err
	}
	if err = w.Close(); err != nil {
		return err
	}
	return client.Quit()
}
func (a *Auth) EmailVerify(challenge, code, previous string) (string, string, error) {
	if !a.EmailEnabled() {
		return "", "", fail(503, "Вход по почте пока не настроен.")
	}
	var email, token string
	err := transact(a.emails, func(tx *sql.Tx) error {
		var address, digest string
		now := nowUnix()
		err := tx.QueryRow("SELECT email,digest FROM challenges WHERE id=? AND attempts<5 AND sent_at>?", challenge, now-600).Scan(&address, &digest)
		if errors.Is(err, sql.ErrNoRows) {
			return nil
		}
		if err != nil {
			return err
		}
		if !hmac.Equal([]byte(digest), []byte(a.codeHash(challenge, code))) {
			_, err = tx.Exec("UPDATE challenges SET attempts=attempts+1 WHERE id=?", challenge)
			return err
		}
		if _, err = tx.Exec("UPDATE challenges SET attempts=5 WHERE id=?", challenge); err != nil {
			return err
		}
		if _, err = tx.Exec("DELETE FROM sessions WHERE expires<=? OR digest=?", now, tokenDigest(previous)); err != nil {
			return err
		}
		token = randomToken(32)
		email = address
		_, err = tx.Exec("INSERT INTO sessions VALUES (?,?,?)", tokenDigest(token), email, now+sessionTTL)
		return err
	})
	if err == nil && token == "" {
		err = fail(401, "Код неверен или истёк. При необходимости запросите новый.")
	}
	return email, token, err
}
func (a *Auth) SessionEmail(token string) (string, error) {
	if token == "" || !a.EmailEnabled() {
		return "", nil
	}
	var email string
	err := a.emails.QueryRow("SELECT email FROM sessions WHERE digest=? AND expires>?", tokenDigest(token), nowUnix()).Scan(&email)
	if errors.Is(err, sql.ErrNoRows) {
		err = nil
	}
	return email, err
}
func (a *Auth) LogoutEmail(token string) error {
	if token == "" || !a.EmailEnabled() {
		return nil
	}
	_, err := a.emails.Exec("DELETE FROM sessions WHERE digest=?", tokenDigest(token))
	return err
}

type identityPayload struct {
	FIO      string `json:"fio"`
	IAT      int64  `json:"iat"`
	Digest   string `json:"request_hash"`
	BodyHash string `json:"body_sha256"`
	JTI      string `json:"jti"`
}

func requestHash(messages []Message, model *string) string {
	pairs := make([][]string, 0, len(messages))
	for _, m := range messages {
		pairs = append(pairs, []string{m.Role, m.Content})
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	enc.Encode([]any{model, pairs})
	raw := bytes.TrimSuffix(buf.Bytes(), []byte("\n"))
	return sha(raw)
}
func (a *Auth) VerifyIdentity(ctx context.Context, token string, messages []Message, model *string, body []byte, zipMode bool) (string, error) {
	if len(a.key) != 32 || len(token) > 4096 || strings.ContainsAny(token, "\r\n") {
		return "", invalidIdentity
	}
	var plaintext []byte
	var fingerprint, digest string
	var err error
	if zipMode {
		if !strings.HasPrefix(token, "z1.") {
			return "", invalidIdentity
		}
		raw, e := base64.StdEncoding.DecodeString(token[3:])
		if e != nil {
			return "", invalidIdentity
		}
		plaintext, err = decryptZIP(raw, a.cfg.FIOKey)
		digest = sha(body)
	} else {
		if !strings.HasPrefix(token, "v1.") {
			return "", invalidIdentity
		}
		raw, e := base64.URLEncoding.DecodeString(token[3:])
		if e != nil {
			raw, e = base64.StdEncoding.DecodeString(token[3:])
		}
		if e != nil || len(raw) < 29 {
			return "", invalidIdentity
		}
		block, _ := aes.NewCipher(a.key)
		gcm, _ := cipher.NewGCM(block)
		plaintext, err = gcm.Open(nil, raw[:12], raw[12:], []byte("ppbz:chat:fio:v1"))
		fingerprint = sha(raw)
		digest = requestHash(messages, model)
	}
	if err != nil {
		return "", invalidIdentity
	}
	var p identityPayload
	now := nowUnix()
	if json.Unmarshal(plaintext, &p) != nil || strings.TrimSpace(p.FIO) == "" || utf8.RuneCountInString(p.FIO) > 300 || p.IAT > now+30 || now >= p.IAT+int64(a.cfg.FIOTTL) {
		return "", invalidIdentity
	}
	actual := p.Digest
	if zipMode {
		actual = p.BodyHash
		raw, e := hex.DecodeString(strings.ReplaceAll(p.JTI, "-", ""))
		if e != nil || len(raw) != 16 {
			return "", invalidIdentity
		}
		fingerprint = sha(append([]byte("z1:"), raw...))
	}
	if !hmac.Equal([]byte(actual), []byte(digest)) {
		return "", invalidIdentity
	}
	err = transact(a.tokens, func(tx *sql.Tx) error {
		if _, err := tx.ExecContext(ctx, "DELETE FROM used_tokens WHERE expires_at<=?", now); err != nil {
			return err
		}
		res, err := tx.ExecContext(ctx, "INSERT OR IGNORE INTO used_tokens VALUES (?,?)", fingerprint, p.IAT+int64(a.cfg.FIOTTL))
		if err != nil {
			return err
		}
		n, err := res.RowsAffected()
		if err != nil {
			return err
		}
		if n != 1 {
			return invalidIdentity
		}
		return nil
	})
	if err != nil {
		return "", err
	}
	return p.FIO, nil
}
func (a *Auth) EncryptIdentity(fio string, messages []Message, model *string) (string, error) {
	return encryptIdentity(a.key, fio, messages, model)
}
func EncryptRequest(keyText, fio string, messages []Message, model *string) (string, error) {
	key, err := base64.URLEncoding.DecodeString(keyText)
	if err != nil {
		key, err = base64.StdEncoding.DecodeString(keyText)
	}
	if err != nil {
		return "", invalidIdentity
	}
	return encryptIdentity(key, fio, messages, model)
}
func encryptIdentity(key []byte, fio string, messages []Message, model *string) (string, error) {
	if len(key) != 32 || strings.TrimSpace(fio) == "" || utf8.RuneCountInString(fio) > 300 {
		return "", invalidIdentity
	}
	for _, message := range messages {
		if message.Role != "user" && message.Role != "assistant" {
			return "", invalidIdentity
		}
	}
	if len(messages) == 0 {
		return "", invalidIdentity
	}
	raw, err := json.Marshal(identityPayload{FIO: fio, IAT: nowUnix(), Digest: requestHash(messages, model)})
	if err != nil {
		return "", err
	}
	block, _ := aes.NewCipher(key)
	gcm, _ := cipher.NewGCM(block)
	nonce := make([]byte, 12)
	if _, err = rand.Read(nonce); err != nil {
		return "", err
	}
	return "v1." + base64.URLEncoding.EncodeToString(gcm.Seal(nonce, nonce, raw, []byte("ppbz:chat:fio:v1"))), nil
}

// WinZip AES-256 (AE-1/AE-2): authenticate ciphertext before decrypting the bounded entry.
func decryptZIP(raw []byte, password string) ([]byte, error) {
	archive, err := zip.NewReader(bytes.NewReader(raw), int64(len(raw)))
	if err != nil || len(archive.File) != 1 {
		return nil, invalidIdentity
	}
	f := archive.File[0]
	if f.FileInfo().IsDir() || f.Flags&1 == 0 || f.Method != 99 || f.UncompressedSize64 > 4096 || f.CompressedSize64 < 28 {
		return nil, invalidIdentity
	}
	method := uint16(99)
	for extra := f.Extra; len(extra) >= 4; {
		id, size := binary.LittleEndian.Uint16(extra), int(binary.LittleEndian.Uint16(extra[2:]))
		extra = extra[4:]
		if size > len(extra) {
			return nil, invalidIdentity
		}
		if id == 0x9901 && size == 7 && string(extra[2:4]) == "AE" && extra[4] == 3 {
			method = binary.LittleEndian.Uint16(extra[5:7])
			break
		}
		extra = extra[size:]
	}
	if method != 0 && method != 8 {
		return nil, invalidIdentity
	}
	reader, err := f.OpenRaw()
	if err != nil {
		return nil, invalidIdentity
	}
	data, err := io.ReadAll(io.LimitReader(reader, 4097))
	if err != nil || len(data) < 28 || uint64(len(data)) != f.CompressedSize64 {
		return nil, invalidIdentity
	}
	key, err := pbkdf2.Key(sha1.New, password, data[:16], 1000, 66)
	if err != nil || !hmac.Equal(key[64:], data[16:18]) {
		return nil, invalidIdentity
	}
	encrypted := data[18 : len(data)-10]
	mac := hmac.New(sha1.New, key[32:64])
	mac.Write(encrypted)
	if !hmac.Equal(mac.Sum(nil)[:10], data[len(data)-10:]) {
		return nil, invalidIdentity
	}
	block, _ := aes.NewCipher(key[:32])
	plain := make([]byte, len(encrypted))
	var counter, mask [16]byte
	for i := 0; i < len(encrypted); i += 16 {
		binary.LittleEndian.PutUint32(counter[:], uint32(i/16+1))
		block.Encrypt(mask[:], counter[:])
		for j := 0; j < 16 && i+j < len(encrypted); j++ {
			plain[i+j] = encrypted[i+j] ^ mask[j]
		}
	}
	if method == 8 {
		r := flate.NewReader(bytes.NewReader(plain))
		defer r.Close()
		plain, err = io.ReadAll(io.LimitReader(r, 4097))
		if err != nil {
			return nil, invalidIdentity
		}
	}
	if uint64(len(plain)) != f.UncompressedSize64 {
		return nil, invalidIdentity
	}
	return plain, nil
}
func normalizedFIO(value string) string {
	return strings.ReplaceAll(strings.ToLower(strings.Join(strings.Fields(value), " ")), "ё", "е")
}
func (a *Auth) Allowed(fio string) bool {
	normalized := normalizedFIO(fio)
	if normalized == normalizedFIO("Гость веб-интерфейса") {
		return false
	}
	for _, v := range a.cfg.AllowedFIOs {
		if normalized != "" && normalized == normalizedFIO(v) {
			return true
		}
	}
	return false
}

type loginSMTPAuth struct{ username, password string }

func (a loginSMTPAuth) Start(server *smtp.ServerInfo) (string, []byte, error) {
	if !server.TLS {
		return "", nil, errors.New("SMTP TLS is required")
	}
	return "LOGIN", nil, nil
}
func (a loginSMTPAuth) Next(challenge []byte, more bool) ([]byte, error) {
	if !more {
		return nil, nil
	}
	switch strings.TrimSpace(strings.ToLower(string(challenge))) {
	case "username:", "username":
		return []byte(a.username), nil
	case "password:", "password":
		return []byte(a.password), nil
	default:
		return nil, errors.New("invalid SMTP LOGIN challenge")
	}
}
