import {useCallback, useMemo, useState} from 'react';
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query';

import {toast} from '@sentry/scraps/toast';

import {t} from 'sentry/locale';
import {apiOptions} from 'sentry/utils/api/apiOptions';
import {getApiUrl} from 'sentry/utils/api/getApiUrl';
import {uniqueId} from 'sentry/utils/guid';
import {fetchMutation} from 'sentry/utils/queryClient';
import {RequestError} from 'sentry/utils/requestError/requestError';
import {useOrganization} from 'sentry/utils/useOrganization';
import type {Block, SeerExplorerRunId, ToolResult} from 'sentry/views/seerExplorer/types';

import type {useSeerExplorer} from './useSeerExplorer';

// Prototype: Seer chat on the harness v2 `chat` agent, shaped like `useSeerExplorer`.

const AGENT = 'chat';
const POLL_INTERVAL = 1000;
// The agent answers by calling its output tool with `{answer: string}`.
const OUTPUT_TOOL = 'final_result';

type ContentPart =
  | {text: string; type: 'text'}
  | {arguments: Record<string, unknown>; id: string; name: string; type: 'tool_call'}
  | {text: string; toolCallId: string; toolName: string; type: 'tool_result'};

interface HarnessMessage {
  content: ContentPart[];
  dateCreated: string;
  id: string;
  role: 'user' | 'assistant' | 'tool';
  status: 'queued' | 'stored';
}

interface MessagesPage {
  messages: HarnessMessage[];
  queuedMessages: Array<HarnessMessage | {kind: 'cancel'}>;
}

interface SendResponse {
  conversation?: {id: string};
}

const messagesApiOptions = (orgSlug: string, conversationId: string) =>
  apiOptions.as<MessagesPage>()(
    '/organizations/$organizationIdOrSlug/agents/$agent/conversations/$conversationId/messages/',
    {
      path: {organizationIdOrSlug: orgSlug, agent: AGENT, conversationId},
      query: {limit: 200},
      staleTime: 0,
    }
  );

function textOf(content: ContentPart[]) {
  return content
    .filter(part => part.type === 'text')
    .map(part => part.text)
    .join('\n\n');
}

function isQueuedMessage(entry: MessagesPage['queuedMessages'][number]) {
  return 'role' in entry;
}

/** Whether the latest user message has been answered with the agent's output. */
function isAnswered(messages: HarnessMessage[]) {
  const lastUser = messages.findLastIndex(message => message.role === 'user');
  return messages
    .slice(lastUser + 1)
    .some(message =>
      message.content.some(part => part.type === 'tool_call' && part.name === OUTPUT_TOOL)
    );
}

function toBlocks(messages: HarnessMessage[]): Block[] {
  const blocks: Block[] = [];
  const blockByToolCall = new Map<string, Block>();

  for (const message of messages) {
    if (message.role === 'user') {
      blocks.push({
        id: message.id,
        timestamp: message.dateCreated,
        message: {role: 'user', content: textOf(message.content)},
      });
      continue;
    }

    if (message.role === 'tool') {
      for (const part of message.content) {
        if (part.type !== 'tool_result' || part.toolName === OUTPUT_TOOL) {
          continue;
        }
        const block = blockByToolCall.get(part.toolCallId);
        if (!block) {
          continue;
        }
        const result: ToolResult = {
          content: part.text,
          tool_call_function: part.toolName,
          tool_call_id: part.toolCallId,
        };
        block.tool_results = [...(block.tool_results ?? []), result];
      }
      continue;
    }

    const text = textOf(message.content);
    const calls = message.content.filter(part => part.type === 'tool_call');
    const answer = calls.find(call => call.name === OUTPUT_TOOL)?.arguments.answer;
    const toolCalls = calls.filter(call => call.name !== OUTPUT_TOOL);

    if (toolCalls.length) {
      const block: Block = {
        id: message.id,
        timestamp: message.dateCreated,
        message: {
          role: 'tool_use',
          content: text || null,
          tool_calls: toolCalls.map(call => ({
            id: call.id,
            function: call.name,
            args: JSON.stringify(call.arguments),
          })),
        },
      };
      toolCalls.forEach(call => blockByToolCall.set(call.id, block));
      blocks.push(block);
    } else if (text) {
      blocks.push({
        id: message.id,
        timestamp: message.dateCreated,
        message: {role: 'assistant', content: text},
      });
    }

    if (typeof answer === 'string') {
      blocks.push({
        id: `${message.id}-answer`,
        timestamp: message.dateCreated,
        message: {role: 'assistant', content: answer},
      });
    }
  }
  return blocks;
}

export function useSeerHarnessChat(): ReturnType<typeof useSeerExplorer> {
  const queryClient = useQueryClient();
  const organization = useOrganization({allowNull: true});
  const orgSlug = organization?.slug ?? '';

  const [conversationId, setConversationId] = useState<string | null>(null);
  const [pendingQuery, setPendingQuery] = useState<string | null>(null);

  const {
    data,
    isError,
    error: pollError,
  } = useQuery({
    ...messagesApiOptions(orgSlug, conversationId ?? ''),
    retry: false,
    enabled: !!conversationId && !!orgSlug,
    refetchInterval: query => {
      const page = query.state.data?.json;
      if (query.state.status === 'error' || !page) {
        return query.state.status === 'error' ? false : POLL_INTERVAL;
      }
      return isAnswered(page.messages) && page.queuedMessages.length === 0
        ? false
        : POLL_INTERVAL;
    },
  });

  const {mutate} = useMutation<SendResponse, RequestError, string>({
    mutationFn: query => {
      const message = {content: [{type: 'text', text: query}]};
      const headers = {'Idempotency-Key': uniqueId()};
      if (conversationId) {
        return fetchMutation({
          url: getApiUrl(
            '/organizations/$organizationIdOrSlug/agents/$agent/conversations/$conversationId/messages/',
            {path: {organizationIdOrSlug: orgSlug, agent: AGENT, conversationId}}
          ),
          method: 'POST',
          options: {headers},
          data: message,
        });
      }
      return fetchMutation({
        url: getApiUrl(
          '/organizations/$organizationIdOrSlug/agents/$agent/conversations/',
          {path: {organizationIdOrSlug: orgSlug, agent: AGENT}}
        ),
        method: 'POST',
        options: {headers},
        data: {title: query.slice(0, 255), message},
      });
    },
    onSuccess: response => {
      if (response.conversation) {
        setConversationId(response.conversation.id);
      } else if (conversationId) {
        queryClient.invalidateQueries({
          queryKey: messagesApiOptions(orgSlug, conversationId).queryKey,
        });
      }
    },
    onError: error => {
      const detail = error.responseJSON?.detail;
      toast.error(typeof detail === 'string' ? detail : t('Seer failed to respond.'));
    },
    onSettled: () => setPendingQuery(null),
  });

  const messages = useMemo(() => data?.messages ?? [], [data]);
  const queued = (data?.queuedMessages ?? []).filter(isQueuedMessage);
  const isProcessing =
    pendingQuery !== null ||
    (!!conversationId && (!data || !isAnswered(messages) || queued.length > 0));

  const sessionData = useMemo(() => {
    if (!conversationId && pendingQuery === null) {
      return null;
    }
    const lastActivity = messages.at(-1)?.dateCreated ?? '';
    const blocks = toBlocks([...messages, ...queued]);
    if (pendingQuery !== null) {
      blocks.push({
        id: 'pending-user',
        timestamp: lastActivity,
        message: {role: 'user', content: pendingQuery},
      });
    }
    if (isProcessing) {
      blocks.push({
        id: 'pending-assistant',
        timestamp: lastActivity,
        message: {role: 'assistant', content: null},
        loading: true,
      });
    }
    return {
      status: isProcessing ? ('processing' as const) : ('completed' as const),
      updated_at: lastActivity,
      blocks,
    };
  }, [conversationId, pendingQuery, messages, queued, isProcessing]);

  const sendMessage = useCallback(
    (query: string) => {
      if (!orgSlug) {
        return;
      }
      setPendingQuery(query);
      mutate(query);
    },
    [mutate, orgSlug]
  );

  const switchToRun = useCallback((runId: SeerExplorerRunId | null) => {
    setConversationId(runId === null ? null : String(runId));
  }, []);

  const startNewSession = useCallback(() => switchToRun(null), [switchToRun]);

  const interruptRun = useCallback(() => {
    if (!conversationId) {
      return;
    }
    fetchMutation({
      url: getApiUrl(
        '/organizations/$organizationIdOrSlug/agents/$agent/conversations/$conversationId/cancel/',
        {path: {organizationIdOrSlug: orgSlug, agent: AGENT, conversationId}}
      ),
      method: 'POST',
      options: {headers: {'Idempotency-Key': uniqueId()}},
      data: {},
    });
  }, [conversationId, orgSlug]);

  return {
    sessionData,
    featureId: null,
    billingFeature: null,
    ownerOnly: true,
    isPolling: isProcessing,
    isError,
    hasSessionLoadError: false,
    errorStatusCode: pollError instanceof RequestError ? pollError.status : undefined,
    isTimedOut: false,
    sendMessage,
    requestError: null,
    runId: conversationId,
    switchToRun,
    startNewSession,
    interruptRun,
    hasSentInterrupt: false,
    respondToUserInput: () => {},
    chatModelSelection: null,
  };
}
