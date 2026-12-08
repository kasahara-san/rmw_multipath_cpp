/* SPDX-License-Identifier: Apache-2.0
 * Native kernel MPTCP payload test; no transport or scheduler implementation. */
#include <arpa/inet.h>
#include <errno.h>
#include <linux/mptcp.h>
#include <netinet/in.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>

#ifndef SOL_MPTCP
#define SOL_MPTCP 284
#endif
#ifndef MPTCP_INFO
/* Jammy's older installed UAPI lacks this option name; Linux MPTCP UAPI 1. */
#define MPTCP_INFO 1
#endif

struct receive { int fd, failed; size_t received, expected; };

static void *reader(void *argument)
{
    struct receive *r = argument;
    unsigned char bytes[65536];
    while (r->received < r->expected) {
        size_t remaining = r->expected-r->received;
        ssize_t n = recv(r->fd, bytes, remaining < sizeof(bytes) ? remaining : sizeof(bytes), 0);
        if (n <= 0) { r->failed = 1; break; }
        for (ssize_t i = 0; i < n; i++)
            if (bytes[i] != 46) { r->failed = 1; return NULL; }
        r->received += (size_t)n;
    }
    return NULL;
}

int main(int argc, char **argv)
{
    if (argc != 3) { fprintf(stderr, "usage: mptcp_echo_client IPv4 PORT\n"); return 2; }
    char *end;
    long port = strtol(argv[2], &end, 10);
    if (*end || port < 1024 || port > 65535) return 2;
    struct sockaddr_in peer = {.sin_family=AF_INET, .sin_port=htons((unsigned short)port)};
    if (inet_pton(AF_INET, argv[1], &peer.sin_addr) != 1) return 2;
    int fd = socket(AF_INET, SOCK_STREAM, IPPROTO_MPTCP);
    if (fd < 0) { perror("socket(MPTCP)"); return 1; }
    struct timeval timeout = {.tv_sec=8};
    int tos = 46 << 2;
    if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) ||
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) ||
        setsockopt(fd, IPPROTO_IP, IP_TOS, &tos, sizeof(tos)) ||
        connect(fd, (struct sockaddr *)&peer, sizeof(peer))) { perror("connect/options"); close(fd); return 1; }
    /* Allow ADD_ADDR/MP_JOIN to finish before measuring the burst. */
    sleep(2);
    struct receive r = {.fd=fd, .expected=16U*1024U*1024U};
    pthread_t thread;
    if (pthread_create(&thread, NULL, reader, &r)) { close(fd); return 1; }
    unsigned char bytes[65536]; memset(bytes, 46, sizeof(bytes));
    size_t sent = 0;
    while (sent < r.expected) {
        ssize_t n = send(fd, bytes, sizeof(bytes), MSG_NOSIGNAL);
        if (n <= 0) { perror("send"); shutdown(fd, SHUT_RDWR); break; }
        sent += (size_t)n;
    }
    pthread_join(thread, NULL);
    struct mptcp_info info; memset(&info, 0, sizeof(info));
    socklen_t length = sizeof(info);
    int native = getsockopt(fd, SOL_MPTCP, MPTCP_INFO, &info, &length) == 0;
    int ok = native && !(info.mptcpi_flags & MPTCP_INFO_FLAG_FALLBACK) &&
             (info.mptcpi_flags & MPTCP_INFO_FLAG_REMOTE_KEY_RECEIVED) &&
             !r.failed && sent == r.expected && r.received == r.expected;
    printf("{\"status\":\"%s\",\"sent_bytes\":%zu,\"received_bytes\":%zu,"
           "\"payload_verified\":%s,\"native_mptcp\":%s,\"additional_subflows\":%u,"
           "\"mptcp_flags\":%u}\n", ok ? "PASS" : "FAIL", sent, r.received,
           ok ? "true" : "false", native ? "true" : "false", info.mptcpi_subflows,
           info.mptcpi_flags);
    close(fd);
    return ok ? 0 : 1;
}
