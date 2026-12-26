#!/usr/bin/env python3
"""CCL 现场工作台 · 界面皮肤（数字厅风格）

用法（在 CCL-Field 目录下执行，Windows 把 python3 换成 python）:
  python ui-skin/build.py apply  Station/_internal/ccl                              插入或刷新皮肤
  python ui-skin/build.py remove Station/_internal/ccl                              移除，页面恢复原样
  python ui-skin/build.py check  Station/_internal/ccl ui-skin/original-v0.4.15     核对移除后与原版逐字节一致

做法: 在每个页面自带的 <style> 之后插入一段 <style> 和一小段 <script>，页面原有内容不改。
皮肤只在 <html data-ui="dads"> 时生效；data-ui="classic" 时页面按原样显示。apply 可重复执行。"""
import os, re, sys, hashlib

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, 'src')
VERSION = '1'
BEGIN, END = '<!-- ccl-ui-skin:begin v%s -->' % VERSION, '<!-- ccl-ui-skin:end -->'
BLOCK_RE = re.compile(r'\n?<!-- ccl-ui-skin:begin v[0-9]+ -->.*?<!-- ccl-ui-skin:end -->', re.S)

# page file -> (page key, css sources)
PAGES = {
    'live_panel.html': ('panel', ['base', 'usb', 'panel']),
    'setup.html': ('setup', ['base', 'usb', 'setup']),
    'diagnostics.html': ('diag', ['base', 'diag']),
    'm1_line.html': ('m1', ['base', 'line', 'm1']),
    'm2_line.html': ('m2', ['base', 'line', 'm2']),
    'field_console.html': ('records', ['base', 'records']),
    'console.html': ('console', ['base', 'console']),
    'home.html': ('home', ['base', 'line', 'home']),
    'data.html': ('data', ['base', 'line', 'data']),
}

TOKENS = '''html[data-ui="dads"]{
--k:#0017c1;--kh:#00118f;--ka:#000060;--k50:#e8f1fe;--k100:#d9e6ff;--k200:#c5d7fb;--k300:#9db7f9;
--g900:#1a1a1a;--g800:#333;--g700:#4d4d4d;--g600:#666;--g536:#767676;--g500:#7f7f7f;--g420:#949494;--g300:#b3b3b3;--g200:#ccc;--g100:#e6e6e6;--g50:#f2f2f2;
--ok:#197a4b;--okd:#115a36;--okbg:#e6f5ec;--ng:#ce0000;--ngd:#a90000;--ngbg:#fdeeee;--err:#ec0000;
--warn:#ac3e00;--warnd:#8b3200;--warnbg:#ffeee2;--yl:#927200;--ylbar:#ffc700;--ylbg:#fbf5e0;--y300:#ffd43d;
--font:"Noto Sans SC","Noto Sans CJK SC","Microsoft YaHei UI","Microsoft YaHei","PingFang SC","Segoe UI",sans-serif;
--mono:Consolas,"Cascadia Mono","Noto Sans Mono",monospace;
--ink:var(--g900);--muted:var(--g700);--soft:var(--g700);--line:var(--g300);--green:var(--ok);--red:var(--ng);--amber:var(--warn);--tint:var(--okbg);--accent:var(--ok);--text:var(--g900);--teal:var(--ok);--gold:var(--warn);--bad:var(--ng);--navy:#fff;
color-scheme:light}'''

SCRIPT = r'''(function(){var d=document.documentElement,K='ccl_ui',N='ccl_ui_notes',HAS=%HASNOTES%;
function get(k){try{var m=document.cookie.match(new RegExp('(?:^|; )'+k+'=([^;]*)'));if(m)return m[1]}catch(e){}
try{return localStorage.getItem(k)}catch(e){return null}}
function put(k,v){try{document.cookie=k+'='+v+';path=/;max-age=31536000;SameSite=Lax'}catch(e){}
try{localStorage.setItem(k,v)}catch(e){}}
d.setAttribute('data-ui-page','%PAGE%');
d.setAttribute('data-ui',get(K)==='classic'?'classic':'dads');
if(get(N)==='on')d.setAttribute('data-ui-notes','on');
document.addEventListener('DOMContentLoaded',function(){
var main=document.querySelector('main');if(!main)return;
var line=document.createElement('p'),label=document.createElement('span'),sw=document.createElement('button'),notes=document.createElement('button');
line.id='uiSkinSwitch';line.style.cssText='margin:28px 0 10px;font-size:12px;text-align:right;opacity:.8';
sw.type='button';sw.id='uiSkinToggle';sw.style.cssText='font:inherit;cursor:pointer;background:none;border:0;padding:0;margin:0;min-height:0;min-width:0;color:inherit;text-decoration:underline;box-shadow:none;display:inline;width:auto';
notes.type='button';notes.id='uiSkinNotes';
line.append(label,sw);main.append(line);
var host=document.querySelector('header nav')||document.querySelector('header .bar>div:last-child')||document.querySelector('header .bar');
if(host&&HAS){var exit=host.querySelector('#exitDesk');if(exit)host.insertBefore(notes,exit);else host.append(notes)}
function paint(){var dads=d.getAttribute('data-ui')==='dads',on=d.getAttribute('data-ui-notes')==='on';
label.textContent='界面：'+(dads?'新版':'经典')+'　';sw.textContent=dads?'切换到经典界面':'切换到新界面';
notes.style.display=dads?'':'none';notes.textContent=on?'收起说明':'显示说明';notes.setAttribute('aria-pressed',on?'true':'false')}
sw.onclick=function(){var next=d.getAttribute('data-ui')==='dads'?'classic':'dads';put(K,next);d.setAttribute('data-ui',next);paint()};
notes.onclick=function(){var on=d.getAttribute('data-ui-notes')==='on';if(on)d.removeAttribute('data-ui-notes');else d.setAttribute('data-ui-notes','on');put(N,on?'off':'on');paint()};
paint()})})();'''

LICENSE_NOTE = ('/* CCL UI skin v%s. Colours, spacing and component shapes follow the Digital Agency Design System '
                '(https://github.com/digital-go-jp/design-system-example-components-html), MIT License, '
                'Copyright (c) 2025 Digital Agency, Government of Japan. See Licenses/DADS-MIT.txt */' % VERSION)


def split_top(s, sep=','):
    out, depth, cur, quote = [], 0, '', ''
    for ch in s:
        if quote:
            cur += ch
            if ch == quote:
                quote = ''
            continue
        if ch in '"\'':
            quote = ch; cur += ch; continue
        if ch in '([':
            depth += 1
        elif ch in ')]':
            depth -= 1
        if ch == sep and depth == 0:
            out.append(cur); cur = ''
        else:
            cur += ch
    out.append(cur)
    return [x.strip() for x in out if x.strip()]


def scope(css, page):
    """Prefix every selector. Plain selectors get a zero-specificity scope so they tie with (and, coming later,
    win over) the page's own identical selectors; '!!' selectors get a real-specificity scope."""
    css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    weak = ':where(html[data-ui="dads"][data-ui-page="%s"])' % page
    strong = 'html[data-ui="dads"][data-ui-page="%s"]' % page
    notes_off = 'html[data-ui="dads"][data-ui-page="%s"]:not([data-ui-notes="on"])' % page
    out, i, n = [], 0, len(css)
    while i < n:
        j = css.find('{', i)
        if j < 0:
            break
        prelude = css[i:j].strip()
        depth, k = 1, j + 1
        while k < n and depth:
            depth += css[k] == '{'
            depth -= css[k] == '}'
            k += 1
        body = css[j + 1:k - 1]
        if prelude.startswith('@notes'):
            sels = split_top(body.replace('\n', ' '))
            out.append(','.join('%s %s' % (notes_off, s) for s in sels) + '{display:none}')
        elif prelude.startswith('@media') or prelude.startswith('@supports'):
            out.append(prelude + '{' + scope(body, page) + '}')
        elif prelude.startswith('@'):
            out.append(prelude + '{' + body.strip() + '}')
        else:
            sels = []
            for s in split_top(prelude.replace('\n', ' ')):
                if s.startswith('!!'):
                    s = s[2:].strip()
                    sels.append(strong + ' ' + s)
                else:
                    sels.append(weak + ' ' + s)
            decl = ';'.join(x.strip() for x in body.strip().strip(';').split(';') if x.strip())
            out.append(','.join(sels) + '{' + decl + '}')
        i = k
    return '\n'.join(out)


def block(page, sources):
    css = [LICENSE_NOTE, TOKENS]
    for name in sources:
        css.append(scope(open(os.path.join(SRC, name + '.css'), encoding='utf-8').read(), page))
    has_notes = any('@notes' in open(os.path.join(SRC, n + '.css'), encoding='utf-8').read() for n in sources)
    script = SCRIPT.replace('%PAGE%', page).replace('%HASNOTES%', 'true' if has_notes else 'false')
    return '\n' + BEGIN + '\n<style id="uiSkin">\n' + '\n'.join(css) + '\n</style>\n<script>' + script + '</script>\n' + END


def strip(html):
    return BLOCK_RE.sub('', html)


def apply(ccl_dir):
    for name, (page, sources) in PAGES.items():
        path = os.path.join(ccl_dir, name)
        html = strip(open(path, encoding='utf-8', newline='').read())
        at = html.find('</style>')
        if at < 0:
            raise SystemExit('no <style> in ' + name)
        at += len('</style>')
        html = html[:at] + block(page, sources) + html[at:]
        open(path, 'w', encoding='utf-8', newline='').write(html)
        print('applied', name, len(html))


def remove(ccl_dir):
    for name in PAGES:
        path = os.path.join(ccl_dir, name)
        html = open(path, encoding='utf-8', newline='').read()
        open(path, 'w', encoding='utf-8', newline='').write(strip(html))
        print('removed', name)


def check(ccl_dir, orig_dir):
    ok = True
    for name in PAGES:
        a = strip(open(os.path.join(ccl_dir, name), encoding='utf-8', newline='').read()).encode('utf-8')
        b = open(os.path.join(orig_dir, name), 'rb').read()
        same = hashlib.sha256(a).hexdigest() == hashlib.sha256(b).hexdigest()
        ok &= same
        print(name, 'restores to original' if same else 'DIFFERS FROM ORIGINAL')
    return ok


if __name__ == '__main__':
    cmd = sys.argv[1]
    if cmd == 'apply':
        apply(sys.argv[2])
    elif cmd == 'remove':
        remove(sys.argv[2])
    elif cmd == 'check':
        sys.exit(0 if check(sys.argv[2], sys.argv[3]) else 1)
