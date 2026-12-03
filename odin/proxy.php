<?php
/**
 * Reverse-proxy public_html → Flask on HPC1.
 * Browser stays on cs.csub.edu so login cookies work.
 */
$config = require __DIR__ . '/config.php';
$flaskPrefix = '/' . trim($config['flask_prefix'], '/');

$candidates = $config['upstreams'] ?? [$config['upstream'] ?? 'http://127.0.0.1:5000'];
$candidates = array_map(function ($u) { return rtrim($u, '/'); }, (array) $candidates);

/**
 * Private user-owned cache path, never a predictable file directly in shared /tmp.
 */
function csubot_cache_path(array $candidates) {
    $euid = function_exists('posix_geteuid') ? posix_geteuid() : null;
    $home = getenv('HOME');
    if (is_string($home) && $home !== '' && is_dir($home) && is_writable($home)) {
        $dir = rtrim($home, '/') . '/.cache/csubot';
    } else {
        $tag = $euid !== null ? (string) $euid : preg_replace('/[^a-zA-Z0-9_-]/', '_', (string) get_current_user());
        $dir = rtrim(sys_get_temp_dir(), '/') . '/csubot_' . $tag;
    }
    if (!is_dir($dir)) {
        @mkdir($dir, 0700, true);
    }
    if (!is_dir($dir) || is_link($dir)) {
        return null;
    }
    @chmod($dir, 0700);
    if ($euid !== null && @fileowner($dir) !== $euid) {
        return null;
    }
    return $dir . '/upstream_' . md5(implode('|', $candidates)) . '.txt';
}

/**
 * Pick the first upstream whose /health answers. Cached briefly in a private
 * 0700 directory so we do not probe on every asset request.
 */
function csubot_pick_upstream(array $candidates, $flaskPrefix, $verifyTls) {
    $euid = function_exists('posix_geteuid') ? posix_geteuid() : null;
    $cache = csubot_cache_path($candidates);
    if ($cache !== null && is_file($cache) && !is_link($cache) && is_readable($cache)) {
        if (($euid === null || @fileowner($cache) === $euid) && (time() - filemtime($cache)) < 30) {
            $cached = trim((string) @file_get_contents($cache));
            if ($cached !== '' && in_array($cached, $candidates, true)) {
                return $cached;
            }
        }
    }
    foreach ($candidates as $candidate) {
        $ch = curl_init($candidate . $flaskPrefix . '/health');
        curl_setopt_array($ch, [
            CURLOPT_RETURNTRANSFER => true,
            CURLOPT_CONNECTTIMEOUT => 2,
            CURLOPT_TIMEOUT        => 4,
            CURLOPT_SSL_VERIFYPEER => $verifyTls,
            CURLOPT_SSL_VERIFYHOST => $verifyTls ? 2 : 0,
        ]);
        $out = curl_exec($ch);
        $code = (int) curl_getinfo($ch, CURLINFO_HTTP_CODE);
        curl_close($ch);
        if ($code === 200 && is_string($out) && strpos($out, '"status"') !== false) {
            if ($cache !== null) {
                $tmp = $cache . '.' . getmypid() . '.tmp';
                if (@file_put_contents($tmp, $candidate) !== false) {
                    @chmod($tmp, 0600);
                    @rename($tmp, $cache);
                }
            }
            return $candidate;
        }
    }
    return null;
}

$verifyTls = (bool) ($config['verify_tls'] ?? true);
$upstream = csubot_pick_upstream($candidates, $flaskPrefix, $verifyTls);

if ($upstream === null) {
    $fallback = $config['fallback_url'] ?? '';
    http_response_code(503);
    header('Content-Type: text/html; charset=utf-8');
    echo '<!DOCTYPE html><html><head><meta charset="utf-8"><title>CSUBot is offline</title>';
    echo '<style>body{font-family:system-ui,sans-serif;background:#f5f6f8;color:#0d1117;display:flex;';
    echo 'min-height:100dvh;align-items:center;justify-content:center;margin:0}';
    echo '.card{background:#fff;border:1px solid #dde0e8;border-radius:20px;padding:40px;max-width:460px}';
    echo 'h1{color:#003087;margin:0 0 8px}h1 span{color:#946200}p{color:#4b5563}code{font-size:.9em}</style>';
    echo '</head><body><div class="card"><h1>CSU<span>Bot</span> is offline</h1>';
    echo '<p>The chat service on HPC1 is not answering right now.</p>';
    if ($fallback !== '') {
        echo '<p>You can try <a href="' . htmlspecialchars($fallback, ENT_QUOTES) . '">the HPC1 address</a> from a campus computer.</p>';
    }
    echo '<p>Owner checklist: run <code>./run_hpc.sh</code> on HPC1.</p>';
    echo '</div></body></html>';
    exit;
}

$publicPrefix = rtrim(str_replace('\\', '/', dirname($_SERVER['SCRIPT_NAME'] ?? '')), '/');
if ($publicPrefix === '/' || $publicPrefix === '.') {
    $publicPrefix = '';
}

$https = (!empty($_SERVER['HTTPS']) && $_SERVER['HTTPS'] !== 'off')
    || ((string)($_SERVER['SERVER_PORT'] ?? '') === '443');
$publicOrigin = ($https ? 'https' : 'http') . '://' . ($_SERVER['HTTP_HOST'] ?? 'localhost');

$path = parse_url($_SERVER['REQUEST_URI'] ?? '/', PHP_URL_PATH) ?: '/';
if ($publicPrefix !== '' && strpos($path, $publicPrefix) === 0) {
    $path = substr($path, strlen($publicPrefix)) ?: '/';
}
if ($path === '' || $path[0] !== '/') {
    $path = '/' . $path;
}
if ($path === '/proxy.php' || $path === '/index.php' || $path === '/config.php') {
    $path = '/';
}

$target = $upstream . $flaskPrefix . $path;
$query = $_SERVER['QUERY_STRING'] ?? '';
if ($query !== '') {
    $target .= '?' . $query;
}

$stream = (strpos($path, '/chat') === 0);
$maxBodyBytes = 1048576;
$method = strtoupper($_SERVER['REQUEST_METHOD'] ?? 'GET');
$body = ($method === 'GET' || $method === 'HEAD')
    ? ''
    : file_get_contents('php://input', false, null, 0, $maxBodyBytes + 1);

if (is_string($body) && strlen($body) > $maxBodyBytes) {
    if ($stream) {
        http_response_code(200);
        header('Content-Type: application/x-ndjson');
        echo json_encode(['error' => 'Request body too large.', 'status' => 413]) . "\n";
    } else {
        http_response_code(413);
        header('Content-Type: application/json; charset=utf-8');
        echo json_encode(['error' => 'Request body too large.']);
    }
    exit;
}

$incoming = [];
if (function_exists('getallheaders')) {
    $incoming = getallheaders() ?: [];
} else {
    foreach ($_SERVER as $key => $value) {
        if (strpos($key, 'HTTP_') === 0) {
            $name = str_replace(' ', '-', ucwords(strtolower(str_replace('_', ' ', substr($key, 5)))));
            $incoming[$name] = $value;
        }
    }
    if (!empty($_SERVER['CONTENT_TYPE'])) {
        $incoming['Content-Type'] = $_SERVER['CONTENT_TYPE'];
    }
}
$reqHeaders = [];
foreach ($incoming as $name => $value) {
    $lname = strtolower($name);
    // accept-encoding is dropped so curl controls compression; we hand the
    // browser a decoded body and strip content-encoding from the response.
    if (in_array($lname, ['host', 'accept-encoding', 'connection', 'keep-alive', 'transfer-encoding', 'te', 'trailer', 'upgrade', 'content-length'], true)) {
        continue;
    }
    // Never pass on what the browser claims about its own address. The only
    // forwarding headers Flask should see are the ones set just below.
    if (in_array($lname, ['x-forwarded-for', 'x-forwarded-proto', 'x-forwarded-host', 'x-forwarded-prefix', 'x-real-ip', 'forwarded'], true)) {
        continue;
    }
    $reqHeaders[] = $name . ': ' . $value;
}
$reqHeaders[] = 'X-Forwarded-For: ' . ($_SERVER['REMOTE_ADDR'] ?? '');
$reqHeaders[] = 'X-Forwarded-Proto: ' . ($https ? 'https' : 'http');
$reqHeaders[] = 'X-Forwarded-Host: ' . ($_SERVER['HTTP_HOST'] ?? '');
$reqHeaders[] = 'X-Forwarded-Prefix: ' . $publicPrefix;
$reqHeaders[] = 'Expect:';

function csubot_rewrite($text, $upstream, $flaskPrefix, $publicOrigin, $publicPrefix) {
    $replacements = [
        $upstream . $flaskPrefix => $publicOrigin . $publicPrefix,
        $flaskPrefix => $publicPrefix,
    ];
    return strtr($text, $replacements);
}

/**
 * Rewrite HTML links/actions while leaving <textarea> contents (staff knowledge
 * files and FAQ answers) untouched.
 */
function csubot_rewrite_html($html, $upstream, $flaskPrefix, $publicOrigin, $publicPrefix) {
    $placeholders = [];
    $masked = preg_replace_callback('/<textarea\b[^>]*>[\s\S]*?<\/textarea>/i', function ($m) use (&$placeholders) {
        $key = "\x00CSUBOT_TA_" . count($placeholders) . "\x00";
        $placeholders[$key] = $m[0];
        return $key;
    }, $html);
    if ($masked === null) {
        return csubot_rewrite($html, $upstream, $flaskPrefix, $publicOrigin, $publicPrefix);
    }
    $rewritten = csubot_rewrite($masked, $upstream, $flaskPrefix, $publicOrigin, $publicPrefix);
    return $placeholders ? strtr($rewritten, $placeholders) : $rewritten;
}

$respHeaders = [];
$ch = curl_init($target);
curl_setopt_array($ch, [
    CURLOPT_CUSTOMREQUEST  => $method,
    CURLOPT_HTTPHEADER     => $reqHeaders,
    CURLOPT_ENCODING       => '',
    CURLOPT_FOLLOWLOCATION => false,
    // No hard total limit: a long answer can legitimately stream for minutes.
    // Give up only if nothing at all arrives for 150s (NGINX cuts at 120s).
    CURLOPT_TIMEOUT        => 0,
    CURLOPT_LOW_SPEED_LIMIT => 1,
    CURLOPT_LOW_SPEED_TIME  => 150,
    CURLOPT_CONNECTTIMEOUT => 10,
    CURLOPT_HEADER         => false,
    CURLOPT_SSL_VERIFYPEER => $verifyTls,
    CURLOPT_SSL_VERIFYHOST => $verifyTls ? 2 : 0,
    CURLOPT_HEADERFUNCTION => function ($ch, $headerLine) use (&$respHeaders) {
        $len = strlen($headerLine);
        $parts = explode(':', $headerLine, 2);
        if (count($parts) === 2) {
            $respHeaders[strtolower(trim($parts[0]))][] = trim($parts[1]);
        }
        return $len;
    },
]);
if ($body !== '' && $body !== false) {
    curl_setopt($ch, CURLOPT_POSTFIELDS, $body);
}

$upstreamFailed = false;
$errorBuffer = '';
if ($stream) {
    curl_setopt($ch, CURLOPT_WRITEFUNCTION, function ($ch, $data) use (&$upstreamFailed, &$errorBuffer) {
        // If HPC1 answered with an error page (e.g. NGINX 504), buffer it and
        // report it as one JSON error line once the response finishes.
        $code = (int) curl_getinfo($ch, CURLINFO_HTTP_CODE);
        if ($upstreamFailed || $code >= 400) {
            $upstreamFailed = true;
            if (strlen($errorBuffer) < 16384) {
                $errorBuffer .= $data;
            }
            return strlen($data);
        }
        echo $data;
        if (function_exists('ob_flush')) {
            @ob_flush();
        }
        flush();
        return strlen($data);
    });
} else {
    curl_setopt($ch, CURLOPT_RETURNTRANSFER, true);
}

if ($stream) {
    http_response_code(200);
    header('Content-Type: application/x-ndjson');
    header('Cache-Control: no-cache');
    header('X-Accel-Buffering: no');
    $ok = curl_exec($ch);
    $status = (int) curl_getinfo($ch, CURLINFO_HTTP_CODE);
    $errno = curl_errno($ch);
    $reason = curl_error($ch);
    curl_close($ch);
    if ($upstreamFailed) {
        $msg = "HPC1 returned HTTP $status before the model answered.";
        $decoded = json_decode($errorBuffer, true);
        if (is_array($decoded) && isset($decoded['error']) && is_string($decoded['error'])) {
            $msg = $decoded['error'];
        }
        echo json_encode(['error' => $msg, 'status' => $status]) . "\n";
        flush();
    } elseif ($ok === false && $status === 0) {
        $msg = ($errno === CURLE_OPERATION_TIMEDOUT)
            ? 'HPC1 did not start answering within 150s. The model is probably overloaded or slow to load. Try again in a moment.'
            : 'Could not reach CSUBot on HPC1' . ($reason ? " ($reason)" : '') . '.';
        echo json_encode(['error' => $msg]) . "\n";
    }
    exit;
}

$responseBody = curl_exec($ch);
$errno = curl_errno($ch);
$status = (int) curl_getinfo($ch, CURLINFO_HTTP_CODE);
$contentType = (string) curl_getinfo($ch, CURLINFO_CONTENT_TYPE);
curl_close($ch);

if ($errno || $responseBody === false) {
    $cache = csubot_cache_path($candidates);
    if ($cache !== null && is_file($cache) && !is_link($cache)) {
        @unlink($cache);
    }
    http_response_code(502);
    header('Content-Type: text/plain; charset=utf-8');
    echo "CSUBot proxy could not reach Flask on HPC1.\n";
    echo "On Odin run: curl -sS {$upstream}{$flaskPrefix}/health\n";
    exit;
}

http_response_code($status ?: 502);

$skip = ['connection', 'keep-alive', 'transfer-encoding', 'content-length', 'content-encoding'];
$cookiePathPattern = '/Path=' . preg_quote($flaskPrefix, '/') . '(?=[;\s]|$)/i';
foreach ($respHeaders as $name => $values) {
    if (in_array($name, $skip, true)) {
        continue;
    }
    foreach ($values as $value) {
        if ($name === 'location') {
            $value = csubot_rewrite($value, $upstream, $flaskPrefix, $publicOrigin, $publicPrefix);
        } elseif ($name === 'set-cookie') {
            $value = preg_replace($cookiePathPattern, 'Path=' . ($publicPrefix === '' ? '/' : $publicPrefix), $value);
            $value = csubot_rewrite($value, $upstream, $flaskPrefix, $publicOrigin, $publicPrefix);
        }
        header($name . ': ' . $value, false);
    }
}

if (stripos($contentType, 'text/html') !== false) {
    $responseBody = csubot_rewrite_html($responseBody, $upstream, $flaskPrefix, $publicOrigin, $publicPrefix);
} else {
    $rewriteTypes = ['text/css', 'text/javascript', 'application/javascript', 'application/json'];
    foreach ($rewriteTypes as $type) {
        if (stripos($contentType, $type) !== false) {
            $responseBody = csubot_rewrite($responseBody, $upstream, $flaskPrefix, $publicOrigin, $publicPrefix);
            break;
        }
    }
}

header('Content-Length: ' . strlen($responseBody));
echo $responseBody;
