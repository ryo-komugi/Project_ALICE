// Execute the real Echo script with a minimal DOM and in-memory HTTP transport.
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const { webcrypto } = require('node:crypto');
const html = fs.readFileSync(path.join(__dirname, '../../ALICE_UI/ALICE_Navigators/Echo/index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

function setup(secure = false) {
    const elements = new Map();
    const posts = new Map();
    const requests = [];
    let loseResponse = false;
    function element() {
        return {value:'', textContent:'', dataset:{}, children:[], listeners:{},
            showModal() { this.open = true; },
            close() { this.open = false; this.listeners.close?.(); },
            focus() {},
            setAttribute(name, value) { this[name] = value; },
            addEventListener(name, listener) { this.listeners[name] = listener; },
            replaceChildren(...children) { this.children = children; },
            append(...children) { this.children.push(...children); }};
    }
    const document = {
        querySelector(selector) {
            if (!elements.has(selector)) elements.set(selector, element());
            return elements.get(selector);
        },
        createElement: element,
        getElementById(id) { return this.querySelector('#' + id); },
    };
    const crypto = {getRandomValues: webcrypto.getRandomValues.bind(webcrypto)};
    if (secure) crypto.randomUUID = webcrypto.randomUUID.bind(webcrypto);
    const context = vm.createContext({document, crypto, Uint8Array, URLSearchParams,
        fetch: async (url, options = {}) => {
            if (url.startsWith('/echo/api/moderation/')) {
                const {pin, ids} = JSON.parse(options.body);
                if (pin !== '0000') return {ok:false, json:async () => ({detail:'暗証番号が違います。'})};
                if (url.endsWith('/open')) return {ok:true, json:async () => ({messages:[...posts.values()].reverse()})};
                for (const [key, item] of posts) if (ids.includes(item.id)) posts.delete(key);
                return {ok:true, json:async () => ({deleted:ids.length})};
            }
            if (options.method === 'POST') {
                const data = JSON.parse(options.body);
                assert.match(data.request_key, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
                requests.push(data);
                posts.set(data.request_key, {id:posts.size+1, body:data.message, created_at:1000 + posts.size});
                if (loseResponse) { loseResponse = false; throw new Error('connection lost'); }
                return {ok:true, json:async () => ({status:'sent'})};
            }
            const query = new URL(url, 'http://example.test').searchParams.get('q') || '';
            const messages = [...posts.values()].reverse().filter(post => post.body.includes(query));
            return {ok:true, json:async () => ({messages,total:messages.length,page:1})};
        },
    });
    vm.runInContext(script, context);
    const get = id => document.querySelector('#' + id);
    return {get, posts, requests, loseNextResponse:() => {loseResponse = true;},
        async post(text) {
            get('message').value = text;
            get('message').listeners.input();
            await get('post-form').listeners.submit({preventDefault(){}});
        }};
}

for (const secure of [false, true]) {
    test(`repeated submissions render newest posts and clear search (secure=${secure})`, async () => {
        const app = setup(secure);
        app.get('query').value = 'does not match';
        await app.get('search-form').listeners.submit({preventDefault(){}});
        for (let number = 0; number < 6; number++) {
            await app.post(`投稿 ${number}`);
            assert.equal(app.posts.size, number + 1);
            assert.equal(app.get('messages').children[0].children[0].children[0].textContent, `投稿 ${number}`);
        }
        assert.equal(app.get('query').value, '');
        assert.equal(app.get('message').value, '');
        assert.equal(app.get('count').textContent, '0 / 400');
    });
}

test('400-character boundary and retry keys preserve posts', async () => {
    const app = setup();
    await app.post('😀'.repeat(401));
    assert.equal(app.posts.size, 0);
    assert.equal(app.get('send').disabled, true);
    await app.post('😀'.repeat(400));
    assert.equal(app.posts.size, 1);
    app.loseNextResponse();
    await app.post('再送テスト');
    assert.equal(app.get('message').value, '再送テスト');
    assert.equal(app.get('result').dataset.state, 'error');
    await app.post('再送テスト');
    assert.equal(app.requests[1].request_key, app.requests[2].request_key);
    assert.equal(app.posts.size, 2);
    await app.post('再送テスト');
    assert.notEqual(app.requests[2].request_key, app.requests[3].request_key);
    assert.equal(app.posts.size, 3);
});


test('settings PIN, cross-page selection, cancellation, deletion and exit', async () => {
    const {get, posts} = setup();
    for (let id = 1; id <= 51; id++) posts.set(id, {id, body:String(id), created_at:id});
    get('settings').onclick();
    assert.equal(get('pin-dialog').open, true);
    get('pin').value = '1234';
    await get('pin-form').onsubmit({preventDefault(){}});
    assert.equal(get('pin-dialog').open, true);
    get('pin').value = '0000';
    await get('pin-form').onsubmit({preventDefault(){}});
    const checkbox = () => get('messages').children[0].children[0].children[0].children[0];
    assert.equal(checkbox().checked, false);
    checkbox().checked = true;
    checkbox().onchange();
    get('ask-delete').onclick();
    assert.equal(get('confirm-dialog').open, true);
    get('decline').onclick();
    assert.equal(posts.size, 51);
    assert.equal(checkbox().checked, true);
    get('select-all').onclick();
    get('next').onclick();
    assert.equal(checkbox().checked, true);
    checkbox().checked = false;
    checkbox().onchange();
    get('ask-delete').onclick();
    posts.set(52, {id:52, body:'new', created_at:52});
    await get('approve').onclick();
    assert.deepEqual([...posts.keys()], [1, 52]);
    get('settings').onclick();
    assert.equal(get('delete-tools').hidden, true);
    assert.equal(get('pin-dialog').open, false);
});
