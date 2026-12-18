<script>
  // 서버 로그(watch.log)를 실시간으로 따라간다.
  //
  // 먼저 /api/logs로 최근 줄과 스트림 위치를 받고, WebSocket(/ws/logs)을 연다.
  // WS가 닿지 않으면(앞단이 /ws/를 넘기지 않는 터널 등) /api/logs를 5초마다
  // 다시 받고, 그 사이 WS를 점점 길게 간격을 두며 다시 시도한다.
  // 서버 쪽 설명은 web/logstream.py에 있다.
  import { onDestroy, onMount } from 'svelte'
  import { get } from '../lib/api.js'

  const LINES = 300 // 처음에 받아 올 줄 수
  const KEEP = 2000 // 화면에 들고 있는 최대 줄 수 (서버의 BACKLOG와 같다)
  const POLL_MS = 5000
  const BACKOFF_MAX = 30000

  let lines = $state([])
  let note = $state('')
  let error = $state(null)
  // live: WS로 받는 중 · connecting: 여는 중 · polling: WS 없이 폴링 · stopped: 권한 없음
  let mode = $state('connecting')
  let follow = $state(true) // 맨 아래에 붙어 있으면 새 줄을 따라 내려간다
  let box = $state(null)

  let stream = null // 서버가 알려 준 { path, port, http_port } 또는 null
  let ws = null
  let timer = null
  let nextWsAt = 0
  let backoff = 1000
  let dead = false

  function wsUrl() {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:'
    // 앞단 없이 waitress(8787)에 바로 붙은 화면이면 같은 주소의 /ws/로는 닿지
    // 않는다(WSGI라 업그레이드를 못 한다) — 스트림 포트로 바꿔 붙는다.
    const direct = location.port === String(stream.http_port)
    const host = direct ? `${location.hostname}:${stream.port}` : location.host
    return `${proto}//${host}${stream.path}?lines=${LINES}`
  }

  function schedule(ms) {
    clearTimeout(timer)
    timer = setTimeout(tick, ms)
  }

  // WS가 없을 때만 돈다: 최근 줄을 받아 두고, 때가 되면 WS를 다시 연다.
  async function tick() {
    timer = null
    if (dead || ws) return
    try {
      const data = await get(`/api/logs?lines=${LINES}`)
      if (dead || ws) return
      lines = data.lines
      note = data.note || ''
      stream = data.stream || null
      error = null
    } catch (exc) {
      if (dead) return
      error = exc.message
      if (exc.unauthorized || exc.forbidden) {
        mode = 'stopped' // 다시 해 봐야 똑같다
        return
      }
    }
    if (stream && Date.now() >= nextWsAt) {
      connect()
      return
    }
    mode = 'polling'
    const untilWs = stream ? Math.max(0, nextWsAt - Date.now()) : POLL_MS
    schedule(Math.min(POLL_MS, untilWs))
  }

  function connect() {
    mode = 'connecting'
    let sock
    try {
      sock = new WebSocket(wsUrl())
    } catch {
      retryLater(false)
      return
    }
    ws = sock
    let opened = false

    sock.onopen = () => {
      opened = true
      backoff = 1000
      mode = 'live'
      error = null
    }
    sock.onmessage = (ev) => {
      let msg
      try {
        msg = JSON.parse(ev.data)
      } catch {
        return
      }
      if (msg.type === 'snapshot') {
        lines = msg.lines
        note = msg.note || ''
      } else if (msg.type === 'lines' && msg.lines.length) {
        const next = lines.concat(msg.lines)
        lines = next.length > KEEP ? next.slice(-KEEP) : next
        note = ''
      }
    }
    sock.onclose = () => {
      if (ws !== sock) return
      ws = null
      if (!dead) retryLater(opened)
    }
  }

  function retryLater(wasOpen) {
    nextWsAt = Date.now() + backoff
    backoff = Math.min(backoff * 2, BACKOFF_MAX)
    mode = 'polling'
    // 끊긴 사이의 줄은 /api/logs로 바로 채운다. 열리지도 않았으면 서두를 것 없다.
    schedule(wasOpen ? 0 : Math.min(POLL_MS, backoff))
  }

  function reconnect() {
    ws?.close()
    ws = null
    nextWsAt = 0
    backoff = 1000
    mode = 'connecting'
    schedule(0)
  }

  function onScroll() {
    follow = box.scrollHeight - box.scrollTop - box.clientHeight < 24
  }

  function toBottom() {
    follow = true
    box.scrollTop = box.scrollHeight
  }

  $effect(() => {
    lines // 줄이 바뀔 때마다 (DOM 갱신 뒤에 돈다)
    if (follow && box) box.scrollTop = box.scrollHeight
  })

  onMount(() => schedule(0))
  onDestroy(() => {
    dead = true
    clearTimeout(timer)
    ws?.close()
    ws = null
  })
</script>

<div class="stack">
  <div class="spread">
    <div class="row small">
      {#if mode === 'live'}
        <span class="badge ok">● 실시간</span>
      {:else if mode === 'connecting'}
        <span class="badge">연결 중…</span>
      {:else if mode === 'polling'}
        <span
          class="badge warn"
          title={stream
            ? '로그 스트림(WebSocket)에 닿지 않습니다. 앞단 프록시가 /ws/를 넘기는지 확인하세요.'
            : '서버의 로그 스트림이 꺼져 있습니다 (--no-ws 또는 포트 충돌).'}
          >5초마다 새로 고침</span>
      {/if}
      <span class="muted">{lines.length}줄</span>
    </div>
    <div class="row">
      {#if !follow}
        <button class="ghost small" onclick={toBottom}>맨 아래로</button>
      {/if}
      {#if mode !== 'live'}
        <button class="ghost small" onclick={reconnect}>다시 연결</button>
      {/if}
    </div>
  </div>

  {#if error}
    <div class="small err-text">{error}</div>
  {/if}

  {#if note && lines.length === 0}
    <div class="empty">{note}</div>
  {:else}
    <pre class="logs" bind:this={box} onscroll={onScroll}>{lines.join('\n')}</pre>
  {/if}
</div>

<style>
  .logs {
    background: var(--panel-2);
    border-radius: 8px;
    padding: 10px 12px;
    max-height: 62vh;
    overflow: auto;
    line-height: 1.5;
  }
  .err-text {
    color: var(--accent);
  }
</style>
