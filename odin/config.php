<?php
/**
 * Where Flask lives, in priority order. proxy.php probes /health on each and
 * uses the first one that answers.
 */
return [
    'upstreams' => [
        // Through Alberto's NGINX. Odin can reach HPC1 on 443, so this needs
        // no firewall change.
        'https://hpc1.csub.edu',
        // Direct to gunicorn, only if the admin opens Odin -> HPC1 TCP 5000.
        'http://hpc1.csub.edu:5000',
    ],
    'flask_prefix' => '/ab-sayed',

    // Verify hpc1.csub.edu's TLS certificate on upstream requests.
    'verify_tls' => true,

    // Shown if no upstream answers.
    'fallback_url' => 'https://hpc1.csub.edu/ab-sayed/',
];
