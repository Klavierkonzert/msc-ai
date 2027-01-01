# Exact, Long and Seer Attention

**Keywords**: _Long context, LLM inference, Decoding, Masked Self-Attention, KV Cache, GQA, PagedAttention, FlashAttention, RoPE, LongRoPE, Sparse Attention, Quest, SeerAttention-R._


#### Contents
- [Exact Attention Optimisation](#exact-attn)
- [Long Context](#long-context)
- [Sparse Attention - SeerAttention-R](#sparse-attention)



<a id="exact-attn"></a>

# Introduction - Exact Attention Optimisation

This section introduces modern approaches to **Exact Attention** used in LLMs from the very basics. A prepared reader may freely skip this section, however it can be useful to consult, as the introduced notations will be used across the whole post.

## Attention

Given an input prompt sequence of length $t_0$, **LLM inference** in **decoders** tracks two phases:

0. **Prefilling** - the phase right before generating the first output token, which constructs the KV cache out of prompt tokens, employing causal **masked self-attention**. Prompt tokens are mapped to the key, query and value projections (stacked into matrices $\mathbf Q_0, \mathbf K_0, \mathbf V_0 \in \mathbb R^{t_0 \times d}$). Since the whole sequence is already known, attention is calculated **in parallel** as the whole bulk. $\mathbf K_0$ and $\mathbf V_0$ are then kept in GPU memory (HBM) so that they don't have to be recomputed again, while query matrix $\mathbf Q_0$ is discarded. _In encoder-decoder architectures this step also includes *cross-attention*_. Finally, the last token is fed to the model's head to sample the first token. The next token's key and value representations are appended to $\mathbf K_0, \mathbf V_0$.

1. **Decoding**: a newly output token $\tau_t$ attends to keys and values $\mathbf K_t, \mathbf V_t$ of the processed sequence so far (**_prefix_**), indexed from $-t_0$ to $t$, and the next token $\tau_{t+1}$ is sampled. The autoregressive nature of this phase is exactly what makes it difficult to parallelize, in contrast to other attention layers, and one cannot simply calculate attention for the whole sequence.

For the given sequence, composed of prompt tokens (whose $K,V$ projections are cached) and appended newly generated output tokens, attention is calculated as follows:

<a id="eq-0"></a>

$$\displaystyle Attn(t) = \text{softmax}\left(\mathbf{Q K^T}{\sqrt{d^{-1}}}\right)\mathbf V \in \mathbb R^{t \times d}\tag{0}$$

_For simplification,_ $\sqrt{d^{-1}}$ _is dropped in exponents in all the derivations below._

In the decoding phase these autoregressively filled matrices $\mathbf Q\equiv\mathbf Q_t \in \mathbb R^{t \times d};\ \mathbf K \equiv\mathbf K_t,\ \mathbf V\equiv \mathbf V_t \in \mathbb R^{(t+t_0) \times d}$ are query-, key- and value-projection vectors (packed into matrices rowwise) respectively, obtained after projecting a sequence of tokens' embeddings $\{\mathbf e_t\}$ by 3 different projection matrices $\mathbf W^{Q,K,V} \in \mathbb R^{d \times d}$, and assembled at timestep $t$ of the decoding process, where $t_0$ is the length of the prompt sequence, and $d$ is the dimension of input tokens' embeddings.

In modern _long reasoning_, LLMs predominantly drop explicit cross-attention layers in favour of concatenating everything into one long prompt, whose cached attention keys and values are kept in HBM and read with significant latency as opposed to on-chip memory (SRAM). That's why accelerating GPU access to self-attention values is crucial.

### Multi-Head Attention

In standard **Multi-Head Attention (MHA)**, tokens' embeddings are split across $H$ projection heads of decreased dimension ($d_{\text{head}}=d/H$), which execute attention pass-through independently in parallel and are concatenated afterward and translated into an aggregated attention using a learnable matrix ($\mathbf W^O\in \mathbb R^{d\times d}$). Since we focus mainly on decoder models, MHA query, key, and value heads all receive the same input embeddings, and hence we call it **multi-head self-attention**.

What is important in the context of this blog-post is that $H$ scales as model size increases, which allows for parallel decoding across a GPU's streaming multiprocessors.

_Unless stated otherwise, [**Eq. (0)**](#eq-0) and all subsequent derivations describe a single attention head. At the same time, wherever cross-head structure matters, <!-- — specifically in GQA and SeerAttention-R's group-shared sparsity —--> it will be discussed explicitly. When it's necessary, $d_{\text{head}}$ and $d$ will be distinguished._

## Autoregressive KV Cache

To avoid recomputing key and value projections for the entire prefix at every decoding step, a natural fix is to cache past projections in HBM and reuse them whenever a newly generated token queries the sequence.

<a id="eq-1"></a>

Let $\mathbf a_t=\text{softmax}\left(\mathbf q_t \mathbf K_{t}^\mathbf T\right)\mathbf V_t \in \mathbb R^{1\times d}$ be the attention computed for the newly generated token $\tau_t$ at timestep $t$, and $\mathbf q_t,\ \mathbf k_t,\ \mathbf v_t$ be the query, key and value projections of $\tau_t$. One can clearly decompose masked self-attention as follows:

$$Attn(t) = \text{softmax}\left(\mathbf Q_t \mathbf{K^T}_{t} \right)\mathbf V_t = \begin{bmatrix}
    Attn(t-1)\\
    \mathbf a_t
\end{bmatrix} 
\tag{1}$$


<a id="last-row-attention"></a>
<a id="eq-2"></a>

In its turn, the last row is decomposed as

$$\mathbf a_t \equiv
    \text{softmax}\left(\mathbf q_t  \begin{bmatrix} \mathbf K_{t-1}^\mathbf{T},\ \mathbf k_t^\mathbf{T} \end{bmatrix}\right)
    \begin{bmatrix}
    \mathbf V_{t-1} \\
    \mathbf v_t
\end{bmatrix}
\tag{2}
$$

Since attention of the previous $i<t$ tokens does not change, it suffices to calculate only this attention vector at each step $t$, while appending key- and value-projections of the last token to the KV cache $(\mathbf K_t, \mathbf V_t)$. This fact will be widely used in the further derivations. As a result, the computation complexity decreases from $\mathcal{O}((t_0+t)^2d)$ to $\mathcal{O}((t_0 + t)d)$ per step, or $\mathcal{O}((t_0 t+ t^2/2)d)$ in total — however, at the cost of keeping the accumulated cache in HBM. As long as the prefix length is small this is not a problem, but for large token contexts it becomes a dominant constraint both in terms of size and memory access speed.



<div style="break-after: page;"></div>

## Arithmetic intensity and What Is Being Optimised
<!-- or Arithmetic Intensity of Loading GPU and HBM -->
Modern GPU hardware has computational capacity orders of magnitude higher than memory bandwidth. This allows efficient parallel attention computations, e.g. in cross-attention, but becomes a bottleneck in autoregressive decoding, where data has to travel back and forth from HBM to SRAM/registers (**bandwidth bound**). This necessitates various optimisations and modifications of self-attention calculations, all of which try to reduce memory overheads first. To properly describe how effectively this can be done one can employ the notion of <u>**arithmetic intensity**, defined as the number of arithmetic operations per byte of memory access required to run the computation</u>:

$$\alpha=\frac{\text{\char35 FLOPS}}{\text{\char35 bytes}} \tag{3}$$

Applied to **[Eq. 2](#eq-2)** (computing the attention for a single query vector against a sequence), and then summed up for tokens $1,\dots,t$, this yields

$$\alpha\propto\frac{\overbrace{(t_0t+t^2/2)d}^{\text{attn.}}\ \ \ \ \ \ \ \ \ \ \ \ \ \  +\ \ \ \ \ \ \ \ \ \ \  \overbrace{\ td^2}^{\text{proj. } \mathbf W^{Q,K,V}\text{/head} \times H \text{ heads}}}{\underbrace{(t_0t+t^2/2)d}_{\text{KV cache}} + \underbrace{(t_0t+t^2/2)H}_{\text{attn. scores} \times H \text{ heads}} + \underbrace{td^2}_{\text{proj. weights } \mathbf W^{Q,K,V}}\ \ \ } \equiv \frac{(t_0+t/2)d + d^2}{(t_0+t/2)(d+H)+d^2}<1$$

During the course of the current discussion this is a target function that has to be **maximised**.

Since modern GPUs highly specialise in matrix computations (by employing tensor cores), their maximal theoretical performance (FLOPS) is tied to matrix operations (`matmul`), and it's crucial for maximising arithmetic intensity to reduce the number of `non-matmul` operations. This is done by...

<details>
  <summary>
    <b>Spoiler</b>
    <span class="icon"></span>
  </summary>

  attacking the terms in the expression above from different sides, as described in related chapters:
  - **Operator fusion** ([FlashAttention](#flashattention)) eliminates $(...)H$ by cutting off intermediate HBM traffic
  - [GQA](#gqa) raises $\alpha$ up to $g$, which can be increased further by batching or speculative decoding (as discussed [later](#tile-traversal))
  - [Sparse Attention](#sparse-attention) targets $td$ by selecting important KV cache chunks to load, while skipping the rest from HBM reads (or optionally offloading them).

</details>

Once we're close to our peak teraflops, we are considered to be **compute bound**, but this is out of the scope of the current discussion.

> For detailed motivation see this blog [Making Deep Learning Go Brrrr From First Principles](https://horace.io/brrr_intro.html), and for further derivations and calculations see [first chapters in this blog](https://astralord.github.io/posts/transformer-inference-optimization-toolset/#arithmetic-intensity-vs-opsbyte).

<div style="break-after: page;"></div>

## Optimization of KV Cache Structure
### GQA

**Grouped query attention** ([Ainslie et al., 2023](https://arxiv.org/abs/2305.13245)) divides query heads into $G$ groups, each of which shares a single key head and value head, thus substantially decreasing memory requirements associated with KV cache during decoding while preserving near-optimal quality.

Given $H$ query heads, the number of key-value heads is defined as $G=H/g$, where $g$ is the number of query heads in each group corresponding to one key-value pair, while the dimension of key-value heads is still the same as query heads ($d/H$). If $g=1$, GQA turns into MHA. The larger the group size, the less memory is necessary to allocate for KV cache — however, at the cost of decreased quality of attention approximation. Since larger models suffer relatively less from memory bandwidth overhead while scaling $H$ as model size increases, GQA scales the arithmetic intensity of attention in _the long context_ as

$$\alpha \propto \frac{\overbrace{(t_0t+t^2/2)d}^{\text{same as above}} \ \ \ \ \ \ \ \ \ \ +\ \ \ \ \ \  \overbrace{t(d^2 + (H/g)(d \cdot d/H))}^{\text{proj.: } \mathbf W^Q + \mathbf W^{K,V}}}{\underbrace{(t_0t+t^2/2)d/g}_{\text{reduced cache}} + (t_0t+t^2/2)H + \underbrace{t(d^2 + d^2/g)}_{\text{weights: } \mathbf W^Q + \mathbf W^{K,V}}} \equiv \frac{(t_0+t/2)d + d^2(1+g^{-1})}{(t_0+t/2)(dg^{-1} + H) + d^2(1+g^{-1})} \approx g$$

for $t_0 + t/2 \gg (g+1)d$ and $g \ll d_{\text{head}}$ (or once FlashAttention removes the $H$ term).

<a id="fig-gqa"></a>
<!--set 50 or 70% size -->
<img src="https://arxiv.org/html/2305.13245v3/images/gmq_architecture.png" style="display: block; max-width: 70%; height: auto; margin-inline: auto;">
<p align="center"> Figure 0: Grouped query attention scheme illustrated for $g=2$ and $H=8$. Illustration from the original paper.</p>



<div style="break-after: page;"></div>

### PagedAttention

The default way of allocating KV Cache is using a contiguous bulk of HBM memory. However, there are two problems that arise:
1) Multiple sequences generated at once (in **parallel decoding** or **beam search**) usually have different lengths in the same batch, and can share some of the KV cache (e.g. context). In such a case sharing memory is at least impractical, if not infeasible, if it's stored in separate contiguous spaces.
2) KV cache grows and shrinks dynamically as a model generates new tokens; the sequence length $t$ is not known a priori, which becomes a problem on a large scale (e.g. 1M tokens).

**PagedAttention (PA)**, introduced in [Kwon et al., 2023](https://arxiv.org/abs/2309.06180) along with the implementing engine _vLLM_, translates the idea of paging virtual memory in operating systems onto KV cache by splitting it into _logical blocks_ ("pages"), each of which can contain the attention keys and values of a fixed number of tokens. These blocks are stored in a small page table which maps to the _physical blocks_ ("frames") onto which HBM is split (e.g. 16 tokens each). The allocation is performed by a _block engine_ in a non-contiguous manner.

New tokens grow the page table by appending another block. A finished sequence returns all of its blocks to a free list. The attention kernel takes the page table as an extra input and gathers corresponding K/V blocks.

> "KV cache is managed as in OS’s virtual memory: one can think of blocks as pages, tokens as bytes, and requests as processes. This design alleviates internal fragmentation by using relatively small blocks and allocating them on demand. Moreover, it eliminates external fragmentation as all blocks have the same size. Finally, it enables memory sharing at the granularity of a block, across the different sequences associated with the same request or even across the different requests."
> _**Kwon et al., 2023**_

A great interactive visualisation and code of paged KV cache is available [here](https://kvcache.cobanov.dev/#paged).


<div style="break-after: page;"></div>

## FlashAttention
**FlashAttention (FA)** is an attention implementation kernel, introduced in [Dao et al. (2022)](https://arxiv.org/abs/2205.14135), that provides further optimization by making the attention algorithm IO-aware, accounting for read-write overhead between different GPU memory layers (SRAM, HBM).

The core idea is to [**tile the matrices**](#blocked-computation), keep intermediate values in fast on-chip memory (SRAM, registers) and compute attention block by block, while [**accumulating softmax**](#online-softmax) statistics gradually. This moves overhead from attention computations to KV cache access.

The algorithm is based on three optimization techniques built upon each other.

<a id="online-softmax"></a>

### 1. Online SoftMax

The algorithm, presented in [Milakov and Gimelshein (2018)](https://arxiv.org/abs/1805.02867), allows reducing the exponent recomputation in the **robust softmax** formula by storing running maximum score and sum of exponents, while updating when necessary.

<details>
  <summary>
    <b>Formally</b>
    <span class="icon"></span>
  </summary>

For masked self-attention, given timestep $t$, the last $t$-token queries keys and aggregates values as follows:

$$\displaystyle\text{softmax}\left(\mathbf q_t \mathbf K_{t}^{\mathbf{T}}\right)
= \frac{\mathop{\mathbf{exp}}(\mathbf q_t \mathbf K_t^\mathbf{T})}{\displaystyle\sum_{j=-t_0}^t \exp(\mathbf q_t \mathbf k_{j}^\mathbf{T})} \equiv \overbrace{\frac{\mathop{\mathbf{exp}}(\mathbf q_t \mathbf K_t^\mathbf{T} - m_t \mathbf 1)}{\underbrace{\sum_{j=-t_0}^t \exp(\mathbf q_t \mathbf k_j^\mathbf{T} - m_t)}_{\ l_t}}}^{\text{robust softmax: subtr. max score}} \equiv \frac{\mathop{\mathbf{exp}}(\mathbf q_t \mathbf K_t^\mathbf{T} - m_t \mathbf{1})}{\underbrace{l_{t-1} \underbrace{\exp(m_{t-1}-m_t)}_{\text{rescaling the sum}} + \exp(\mathbf q_t \mathbf k_t^\mathbf{T} - m_t)}_{\text{recursion over the index } j=-t_0,\dots,t}} \in \mathbb{R}^{1\times (t+t_0)} \tag{4}$$

where here and below bold $\mathop{\mathbf{exp}}: \mathbb{R}^{1\times (t_0+t)} \rightarrow \mathbb{R}^{1\times (t_0+t)}$ exponentiates each input row-vector's entry independently; $\mathbf{1}\equiv\mathbf{1}_{1\times (t_0+t)}$ is a row-vector of ones; $m_j$ is a recursively updated maximum attention score, introduced for numerical stability (to prevent overflow):

$$m_j := \max(m_{j-1}, \mathbf q_t \mathbf k_j^\mathbf{T}), \quad j=\overline{-t_0,t}; \quad m_{-t_0-1}:=-\infty$$

and $l_j$ is a recursively updated sum of exponents of $(\mathbf q_t \mathbf k_j^\mathbf{T} - m_j)$ scores, with $l_{-t_0-1}:=0$. Both statistics are scalar numbers, which can be updated in parallel. This algorithm does not change calculation complexity, but decreases the number of accesses to HBM (at each step $t$) from $4(t+t_0)$ to $3(t+t_0)$ during decoding, while leaving space complexity unchanged.

</details>



<a id="lazy-attention"></a>

### 2. Lazy Attention
Introduced in [Rabe and Staats (2022)](https://arxiv.org/abs/2112.05682), this implementation modifies attention calculation by recursively updating the attention sum, while delaying division inside the softmax operation until the end of the attention operation.

<details>
  <summary>
    <b>Details</b>
    <span class="icon"></span>
  </summary>

Applying this idea to the online softmax formula [above](#online-softmax), one obtains an expression for _lazy_ self-attention for the last token:

$$\displaystyle \mathbf a_t = \frac{\overbrace{\displaystyle\sum_{j'=-t_0}^{t} \exp(\mathbf q_t \mathbf k_{j'}^\mathbf{T}) \mathbf v_{j'}}^{\text{running weighted sum (not norm.) } \mathbf v^{\ast}_t}}{\underbrace{\displaystyle\sum_{j=-t_0}^t \exp(\mathbf q_t \mathbf k_{j}^\mathbf{T})}_{\text{not normalized } l_t}} \equiv \frac{\mathbf v^\ast_{t-1}\overbrace{\exp(m_{t-1}-m_t)}^{\text{rescaling old } \mathbf v^\ast} +\exp(\mathbf q_t \mathbf k_t^\mathbf{T} - m_t) \mathbf v_t}{\underbrace{l_{t-1} \exp(m_{t-1}-m_t)+ \exp(\mathbf q_t \mathbf k_t^\mathbf{T} - m_t)}_{\text{same trick as above}}}= \frac{\text{updatable } \mathbf v^{\ast}_t}{\text{updatable } l_t} \tag{5}$$

<!-- overbrace exp qk-m_t as p - will be used later -->

Where the sum in the numerator $\mathbf v^\ast_{j'} \in \mathbb R^d,\ \mathbf v^{\ast}_{-t_0-1}:=\mathbf 0$ is calculated recursively over $j'=\overline{-t_0,t}$; and $l_j,\ m_j$ are calculated in the same manner as above; division $\mathbf v^{\ast}_t/l_t$ is performed at the end.

By storing the sum $\mathbf v^{\ast}_t$ in on-chip memory, this attention algorithm never fully materialises the matrices, requiring only $\mathcal{O}(\log t)$ memory _wrt. sequence length_ to store an additional index into the list of queries, as opposed to $\mathcal{O}(t^2)$ of standard calculation. Since all the intermediate parts of the matrix $\mathbf v^{\ast}_{(\cdot)}$ are forgotten over the course of summation, the authors apply checkpointing of the gradients to the summing function to further reuse them in the backpropagation pass.

</details>

In modern **attention kernels**, e.g. in the **FlashAttention** family, the operations of updating stored intermediate results ($l_t$, $m_t$ and $\mathbf v^{\ast}_t$) are fused with matrix multiplications inside kernels to fully utilize GPU gates.

<a id="blocked-computation"></a>

### 3. Blocked Computation
Each output row of attention only needs a corresponding row of the $Q$ matrix and all $K, V$ (see [**Eq. (2)**](#last-row-attention)), thus one can split these matrices into blocks and iterate over blocks: load one $Q$ block and one $K/V$ block into SRAM, compute intermediate scores, accumulate the output partially and repeat.

<u>The algorithm</u> is precisely described and illustrated [in this blog](https://astralord.github.io/posts/transformer-inference-optimization-toolset/#flashattention). The purpose of this subsection expanded below is to make the described relationships more explicit by building parallels with the much simpler algorithm for lazy attention [above](#lazy-attention). _The algorithm presented below represents the second version of FlashAttention (FA-2)._

<details>
  <summary>
    <b>Detailed derivation</b>
    <span class="icon"></span>
  </summary>

Firstly, matrices are blocked as follows:

0) During the **prefilling** phase, $\mathbf Q$ is split into $T_Q=\lceil t_0/B_Q\rceil$ blocks and $\mathbf K, \mathbf V$ are split into $T_{KV}=\lceil t_0/B_{KV}\rceil$ blocks along the sequence dimension (rowwise) to fit into SRAM.
1) In the **decoding** phase $\mathbf Q$ may be split into blocks of size $1$, of size equal to the number of generated tokens (**chunked decoding** or **speculative decoding** ($B_Q>1$)), or the number of stacked tokens $g$ of a Q-group in the case of [**GQA**](#gqa). At the same time, the refilled KV cache is tiled on the go. $T_Q$ — number of query tiles processed in parallel — is usually $1$. _In case of **large speculative trees** it is_ $>1$.
    > To follow the tradition of the previous denotations, in such cases index variable $i$ can be substituted with the "last" index $t$. However, for the sake of generality, $i$ is used here.

Then inside two nested loops — over blocks of $Q$ and $K,V$ — the attention, calculated for the blocks $\mathbf Q_{\char35  i}:=[\mathbf q_{iB_Q}^\mathbf{T},\dots,\mathbf q_{(i+1)B_Q-1}^\mathbf{T}]^\mathbf{T}$ and $\mathbf K_{\char35 j},\mathbf V_{\char35 j}$ (defined analogously) at each step $i,j$ with indexing over blocks (indicated using hash) and dropped normalisation term, looks like this:

<a id="eq-6"></a>

$$\mathbf O_{ij}= \overbrace{\mathop{\mathrm{diag}}^{-1}}^{\text{rowwise div.}} \left(\underbrace{\sum_{j''=1}^{j} \overbrace{\mathop{\mathrm{rowsum}}}^{\text{horiz. sum}}\mathop{\mathbf{exp}}(\mathbf Q_{\char35 i} \mathbf K_{\char35 j''}^\mathbf{T} - \mathbf m_{ij} \mathbf{1})}_{\mathbf l_{ij}\text{ - ``denominator''}}\right)\ \underbrace{\displaystyle\sum_{j'=1}^j \left[\overbrace{\mathop{\mathbf{exp}}(\mathbf Q_{\char35 i} \mathbf K_{\char35 j'}^\mathbf{T} - \mathbf m_{ij}\mathbf{1})}^{\mathbf P_{ij'}} \mathbf V_{\char35 j'}\right]}_{\text{``numerator''}} \in \mathbb R^{B_Q\times d} \tag{6}$$

where $\mathop{\mathbf{exp}}: \mathbb R^{B_Q\times B_{KV}} \rightarrow \mathbb R^{B_Q\times B_{KV}}$ exponentiates its input matrix's entries independently; $\mathbf l_{ij}\in \mathbb R^{B_Q}$ is the accumulated sum of block sums of exponents; $\mathbf m_{ij}=\displaystyle\max_{j^\ast\le j}\mathop{\mathrm{rowmax}}(\mathbf Q_{\char35 i} \mathbf K_{\char35 j^\ast}^\mathbf{T})\in \mathbb R^{B_Q}$ is the running rowmax up to block $\char35 j$; and $\mathbf 1 \equiv \mathbf 1_{1\times B_{KV}}$ is a row-vector of ones.

> The intuition behind this formula can be built upon parallels made with [**Eq. (5)**](#lazy-attention): the left term in the formula represents the denominator (in vector form), while the sum on the right represents the updatable attention sum in matrix form.

These two sums over $j', j''=1,\dots,j$ are **computed recursively** by rescaling old computations and summing up each new contribution as follows, in the exact same manner as in the formula for lazy attention [above](#lazy-attention).

Let's denote the following **blocked variables**:

- running max:

<a style="indent=20%">

$$\mathbf m_{i,j} = \mathop{\mathbf{max}} \left(\mathbf m_{i,j-1},\  \mathop{\mathrm{rowmax}}(\mathbf Q_{\char35 i}\mathbf K_{\char35 j}^\mathbf{T})\right)$$

</a>

- scaling factor:

$$\mathbf r_{ij}= \mathop{\mathbf{exp}}(\mathbf m_{i,j-1} - \mathbf m_{i,j})$$

- new contribution scores exponentiated and scaled:

$$\mathbf P_{ij}= \mathop{\mathbf{exp}}(\mathbf Q_{\char35 i}\mathbf K_{\char35 j}^\mathbf{T} - \mathbf m_{i,j}\mathbf{1}) \in \mathbb{R}^{B_Q \times B_{KV}}$$

- running sum of exponents:

$$\mathbf l_{ij} =\mathbf r_{ij}\odot\mathbf l_{i, j-1} + \mathop{\mathrm{rowsum}}\mathbf P_{ij} \in \mathbb R^{B_Q}$$

_Note that rowwise division by this sum using the left-side operator $\mathop{\mathrm{diag}}^{-1}(\mathbf l_{ij})$ is performed once recursive statistics are already computed ($j=T_{KV}$)._

<a id="eq-7"></a>

> In **FlashAttention-1**, the output block is recurrently updated $\mathbf O_{ij} \leftarrow \mathbf O_{i,j-1}$ on every inner iteration, requiring repeated division and un-division by $\mathbf l$:
>
> $$\mathbf O_{ij} = \mathop{\mathrm{diag}}^{-1}(\mathbf l_{ij}) \left[\mathop{\mathrm{diag}}(\mathbf l_{i,j-1})\mathop{\mathrm{diag}}(\mathbf r_{ij})\mathbf O_{i,j-1} + \mathbf P_{ij} \mathbf V_{\char35 j}\right]$$

In **FlashAttention-2, the division by the sum of exponents** takes place only at the end of iterating over $j$ blocks, so the numerator is not rescaled by $\mathbf l_{i,\cdot}$ every time:

$$\mathbf{\tilde O} _{ij} = \overbrace{\mathop{\mathrm{diag}}(\mathbf r_{ij})}^{\text{rescaling old } \mathbf{\tilde O}} \mathbf{\tilde O} _{i,j-1} + \underbrace{\mathbf P_{ij} \mathbf V_{\char35 j}}_{\text{new contribution}} \tag{7}$$

Finally, when $j=T_{KV}$, division is performed:

$$\mathbf O_i = \mathop{\mathrm{diag}}^{-1}(\mathbf l_{i,T_{KV}})\mathbf{\tilde O} _{i,T_{KV}} \tag{7*}$$

And tracked statistics $\mathbf l_i$ and $\mathbf m_i$ are written to HBM, along with the output block $\mathbf O_{i}$.

The described steps are performed for the next $(i+1)$-th block of the $Q$ matrix. It is not difficult to notice that the algorithmic logic in FA-2 follows the one in [**Eq. 5**](#lazy-attention).

At the end of this algorithm, i.e. once all the Q- and KV-blocks are traversed, the output is exact attention $Attn(t)\equiv [\mathbf O^\mathbf{T}_1,\dots]^\mathbf{T} \equiv [\mathbf a^\mathbf{T}_1,\dots,\mathbf a^\mathbf{T}_t ]^\mathbf{T}$ as in the formula given by [**Eq. (0)**](#eq-0).

</details>

### Different Flash Attention Kernel Versions
All the following versions of the FlashAttention kernel (2, 3, 4) adapt the kernel for different generations of GPUs by exploiting new arithmetic and parallelism capabilities of each generation. More details on this can be found [here](https://astralord.github.io/posts/transformer-inference-optimization-toolset/#flashattention--parallelism).

#### Tile traversal
Most important from the algorithmic point of view was the second version — it swapped the outer and internal loops in the forward pass (and backward pass as well), so that the query blocks are traversed outside, and K/V blocks are traversed inside, as described in the algorithm above. Doing so allowed these optimisations:
- **Independence across query blocks** which allows parallelization across **batch**, **heads**, and **decoded chunks** (in _speculative decoding_) or, _out of the scope of the decoding context, sequence length_. This is especially important in the context of the two [structural optimisations](#optimization-of-kv-cache-structure) described above:
  - [**GQA**](#gqa): multiple <u>query blocks</u> (e.g. of size 1 in ordinary decoding) belonging to the query-heads within one GQA-group can be stacked together to reuse the same K/V tile loaded into SRAM/registers.
  - [**PagedAttention**](#pagedattention): <u>KV cache blocks</u>' size can be set to be equal to PagedAttention's physical page size or its multiple (e.g. 16 or 32 tokens), allowing the internal loop to load a physical HBM page's content (these blocks) directly into on-chip SRAM by simply looking it up from a page table. 
- **Fewer intermediate HBM rewrites/delayed rescaling** by keeping Q's block statistics local, i.e. avoiding repeated writing to HBM, and reducing non-matmul operations.

### Fusion with PagedAttention
PagedAttention prefers small pages (e.g., 16 tokens) to minimize internal fragmentation and maximize prefix sharing, whereas FA2/3 kernels prefer larger KV tiles (64–256 tokens) for coalesced HBM loads.

**Modern kernels gather multiple small pages per KV tile inside the inner loop**, or set the page/block size to match sparse attention blocks ([Quest](#quest) uses 16-token pages, while [SeerAttention-R](#seerattention-r) uses 64-token blocks).

### Complexity and Speedups

<a id="fa2-intensity-analysis"></a>

While the algorithm still keeps quadratic computation complexity _wrt. length of a sequence_ $\mathcal{O}(t(t_0+t)d)$, FlashAttention significantly speeds up computations and reduces HBM access.

<details>
  <summary>
    <b>Notation convention</b> ($\mathrel{\approx:}$)
    <span class="icon"></span>
  </summary>

> Tiling (and later paging or block-sparse masking) operates on whole blocks of size $B_{KV}$, so the actual block-aligned span $L_{KV} := T_{KV} B_{KV}$ only approximates the raw sequence length $t_0+t$ (for instance, when the final block is still being filled). Here $\mathrel{\approx:}$ denotes redefining $t_0+t$ by this block-aligned proxy while preserving its meaning as effective KV context length throughout the derivations that follow.

</details>
<p>

Combined with [GQA](#gqa) ($g>1$), batched inference and speculative decoding ($B_Q>1$), and $t_0+t \mathrel{\approx :} T_{KV} B_{KV} =: L_{KV}$, the algorithm yields the following arithmetic intensity:

$$\alpha \propto \frac{\overbrace{B_Q \  b \  T_Q \  L_{KV} \  d}^{\text{FA-2 attn.}} \ \ \ \ \ +\ \ \ \overbrace{b \  T_Q B_Q d^2 (1+g^{-1})}^{\text{projections}}}{\underbrace{\underbrace{g^{-1} \  b \  T_Q \  L_{KV} \  d}_{\text{KV Cache blocks}} + \underbrace{b \  T_Q B_{Q} \  d}_{Q \rightarrow O \text{ blocks}}}_{\text{FA-2 attn. throughput}} + \underbrace{d^2 (1+g^{-1})}_{\text{proj. weights}}}$$

For speculative decoding when all draft tokens fit in one query tile, the expression simplifies ($T_Q=1, L_Q\equiv B_Q$).

_Worth noticing that projections and FA-2 are actually performed by separate CUDA kernels, and the combined formula blurs things if (and only if) one of them goes compute-bound while the other stays memory-bound (e.g. with large batch size_ $b=256, B_Q=1$_, **projection** becomes compute-bound). However, in this post we concentrate on memory-bound problems._

The intensity naturally splits into two work modes (assuming $L_{KV}\gg g B_Q$, i.e. $Q,O$ memory operations are negligible):
- **Short context**: $L_{KV}b \ll (g+1)d \implies \alpha \propto b B_Q$
- **Long context**: $L_{KV}b \gg (g+1)d \implies \alpha \propto g B_Q$

**Example:**
Assume a model has $d=4096, g=8$. Then with batch size $b=1$ projections dominate attention up to $(g+1)d\approx 37\text{k}$ tokens, while with $b=16$ KV cache takes over by $2.3\text{k}$ tokens. Once the context is pushed up to 128k or 1M, the only resort for increasing arithmetic intensity is targeting $L_{KV}$ via block-sparse decoding ([Quest](#quest) or [SeerAttention-R](#seerattention-r)).

### Where Exact Attention Hits a Wall (>128k)
Even though FA removes the $\mathcal{O}(L^2)$ memory wall by never materialising score and attention matrices in HBM and makes large contexts (128k+) possible, it still hits 4 major problems:

0. **Prefill**: attention scales quadratically _wrt. sequence length_, meaning it overtakes projections at large contexts (causing time-to-first-token to blow up).
1. **Decoding capacity and memory bandwidth bottlenecks**: purely bandwidth-bound as $\alpha\propto g B_Q$.
2. **Decoding parallelism collapse**: the autoregressive setting sets $T_Q=1$, huge KV caches force $b\approx 1$, and GQA reduces the number of KV heads $G$ (leading to underutilisation of streaming multiprocessors). **FlashDecoding** patches this occupancy drop by adding a fourth parallel dimension — splitting the long KV cache across multiple thread blocks and merging their partial outputs with one **extra online-softmax $(m, l)$ reduction kernel**.
3. Once the generated sequence exceeds one GPU's VRAM, it has to be sharded across multiple GPUs (e.g. **RingAttention**), causing massive latency in the context of bandwidth-bound decoding.



<div style="break-after: page;"></div>

# Long Context

Even if hardware optimizations allow us to compute exact attention at 128k–1M tokens, long contexts introduce a second, representational bottleneck: standard positional encodings break down out-of-distribution, and softmax probability mass dilutes across hundreds of thousands of tokens. Addressing these issues requires revisiting how position is injected into attention (**RoPE** and **LongRoPE**) and understanding the structural role of **Attention Sinks**.

> **Why long-context retrieval is hard:** In principle, exact attention lets a query attend to any past token in the KV cache. In practice, models are stress-tested with **Needle-in-a-Haystack (NIAH) (passkey retrieval)** benchmarks — for example, burying *"The secret passkey is 123456789"* deep inside *128k* tokens of unrelated text and asking for it at the end. While modern long-context models now nail simple single-passkey lookups within their trained window, accuracy still degrades sharply when extrapolating past pretraining length, reasoning over multiple scattered facts buried in the middle of dense text (e.g., **RULER**), or aggressively pruning the KV cache — making NIAH a standard test for both RoPE extensions (e.g. LongRoPE) and sparse attention. 
> _Both [Quest](#quest) and [SeerAttention-R](#seerattention-r) use passkey / NIAH / RULER benchmarks to prove their query-aware block selection doesn't drop critical tokens._

## Positional Embeddings

Traditional **positional encodings (PE)**, first introduced in ["Attention is All You Need" (Vaswani et al., 2017)](https://arxiv.org/abs/1706.03762), **add** positional information directly to the tokens' embeddings right before projection matrices ($\mathbf W_Q, \mathbf W_K, \mathbf W_V$) map the embeddings into query, key and value representations.


<details>
  <summary>
    <b>Formally</b>
    <span class="icon"></span>
  </summary>

Given a sequence of embeddings of tokens $\{\mathbf e_t\}$, positional embeddings $\{\mathbf p_t\}$ are added to the embeddings **before** they are fed into projection:

$$\mathbf e_t \rightarrow \mathbf e_t + \mathbf p_t \in \mathbb R^{1\times d}$$

where the row-vector of positional embeddings is defined (reordered) as:

$$\mathbf p_t=\begin{bmatrix}\cos \theta_1 t,\ \sin \theta_1 t, \dots,\ \cos \theta_{d/2}t,\ \sin \theta_{d/2}t\end{bmatrix} \in \mathbb R^{1 \times d}$$

and $\theta_k=\frac{1}{10000^{2k/d}}$ is the positional frequency, where $10000$ is called the _base_.

</details>

Even though this formulation allows for incorporating information about <u>relative distances between tokens in the sequence</u> (see proof below), this information is later diluted by **arbitrarily learnt** projection matrices $\mathbf W_Q, \mathbf W_K$ and slips out from the dot product inside softmax, skewing attention scores.

<details>
  <summary style="text-indent: 40%;">
    <b>PROOF</b>
    <span class="icon"></span>
  </summary>

The definition of PE has two nice **invariance** properties we are interested in:
1) The relative distance between tokens $\tau_t$ and $\tau_{s}$ is the same as between $\tau_{t-h}$ and $\tau_{s-h}$:

$$\lVert \mathbf p_t - \mathbf p_{s}\rVert \equiv \lVert \mathbf p_{t-h} - \mathbf p_{s-h}\rVert$$

2) Their dot product is invariant:

$$\langle \mathbf p_t, \mathbf p_{s}\rangle \equiv \langle \mathbf p_{t-h},\mathbf p_{s-h}\rangle$$

Let's focus on the first one.

Firstly, it's necessary to establish that an $-h$ offset acts as an individual rotation of each pair of coordinates $\forall k=\overline{1,d/2}$. Taking into account the row-like nature of the vectors, one obtains:

$$\begin{bmatrix}\cos \theta_k (t-h)\\\sin\theta_k (t-h) \end{bmatrix}^\mathbf{T} \equiv \begin{bmatrix}\cos\theta_k t\cos\theta_k h + \sin\theta_k h\sin\theta_k t\\ \sin\theta_k t\cos\theta_k h - \sin\theta_k h\cos\theta_k t\end{bmatrix}^\mathbf{T} \equiv \Bigg[\underbrace{\begin{bmatrix}\cos\theta_k h & \sin\theta_k h\\-\sin \theta_k h & \cos \theta_k h \end{bmatrix}}_{\mathbf R_{\theta_k h}^\mathbf{T} \text{ - rotation by angle } -\theta_k h} \begin{bmatrix}\cos \theta_k t\\ \sin\theta_k t\end{bmatrix}\Bigg]^\mathbf{T} \equiv \begin{bmatrix}\cos \theta_k t\\ \sin\theta_k t\end{bmatrix}^\mathbf{T} \mathbf R_{\theta_k h}$$

_Following the tradition outlined before, $\tau_t$ is the last generated token at moment $t$, thus the offset is negative. However, this is only conventional._

Since each such operator is a rotation matrix, it's **orthogonal**, meaning it preserves norms and angles, hence:

$$\displaystyle\left\lVert \mathbf R^\mathbf{T}_{\theta_k h}\left( \begin{bmatrix}\cos \theta_k t \\\sin\theta_k t\end{bmatrix} - \begin{bmatrix}\cos \theta_k s\\\sin\theta_k s\end{bmatrix}\right) \right\rVert \equiv \displaystyle\left\lVert \begin{bmatrix}\cos \theta_k t \\\sin\theta_k t\end{bmatrix} - \begin{bmatrix} \cos \theta_k s \\ \sin\theta_k s\end{bmatrix} \right\rVert \tag{*}$$

Since each such rotation matrix acts on an individual pair of coordinates, the whole action of them together can be represented by their diagonal composition:

<a id="eq-8"></a> <a id="rotary-op-def-eq"></a>

$$\mathbf R_{\Theta, h} = \mathop{\mathrm{diag}}[\mathbf R_{\theta_1 h}, \dots, \mathbf R_{\theta_{d/2} h}] \in \mathbb R^{d\times d} \tag{8}$$

This matrix is orthogonal (independent pairs of rows and columns) and rotates each $k$-th pair of coordinates of the $\mathbf{p}$ vector. Hence it preserves norms and angles:

$$\lVert \mathbf p_{t-h} - \mathbf p_{s-h}\rVert \equiv \lVert (\mathbf p_t - \mathbf p_{s}) \mathbf R_{\Theta, h}\rVert \equiv \lVert \mathbf p_{t} - \mathbf p_{s}\rVert$$

_Note that since we operate on row-vectors, the matrix is applied from the right._

**QED**.

The second statement can be proved in the same manner.

**Remark:**
The introduced operator $\mathbf R_{\Theta, h}$ applied to any position translates it into the token's $-h$ position, while $\mathbf R_{\Theta, h}^\mathbf{T}$ translates it into position $+h$. The RoPE paper uses column-vectors, and thus in the context of RoPE these matrices work vice versa — through transposition, which will be indicated by $\mathbf{T}$ at the top of the operator.
This allows reformulating any position sum or difference as:

$$\mathbf R_{\Theta, h-s}\equiv \mathbf R_{\Theta, h} \mathbf R^\mathbf{T}_{\Theta, s} \equiv (\mathbf R^\mathbf{T}_{\Theta, h}\mathbf R_{\Theta, s})^\mathbf{T} \equiv \mathbf R^\mathbf{T}_{\Theta, s-h}$$

</details>

<details>
  <summary>
    <b>Formally (dilution by projections)</b>
    <span class="icon"></span>
  </summary>

If we consider a pair of tokens such that $\tau_t$ queries token $\tau_{s}$ as a key, inside the softmax operation one has:

$$\overbrace{(\mathbf e_t+\mathbf p_t)\mathbf W_Q}^{\mathbf q_t} \cdot(\overbrace{(\mathbf e_{s}+\mathbf p_{s})\mathbf W_K}^{\mathbf k_s})^\mathbf{T} = (\mathbf e_t+\mathbf p_t)\mathbf W_Q \mathbf W_K^\mathbf{T}(\mathbf e_s+\mathbf p_s)^\mathbf{T}$$

Since projection matrices $\mathbf W_Q, \mathbf W_K$ are arbitrary, their product $\mathbf W_Q \mathbf W_K^\mathbf{T}$ is generally not an orthogonal matrix, and thus does not preserve relative distances and dot products, that is:

$$\mathbf p_{t-h}\mathbf W_Q \mathbf W_K^\mathbf{T}\mathbf p^\mathbf{T}_{s-h} \equiv \mathbf p_t \mathbf R_{\Theta,h}\mathbf W_Q \mathbf W_K^\mathbf{T}\mathbf R_{\Theta,h}^\mathbf{T}\mathbf p^\mathbf{T}_{s} \ne \mathbf p_t\mathbf W_Q \mathbf W_K^\mathbf{T}\mathbf p^\mathbf{T}_{s}$$

and, consequently,

$$\lVert \mathbf p_{t-h}\mathbf W_Q - \mathbf p_{s-h}\mathbf W_K\rVert \equiv \lVert \mathbf p_t\mathbf R_{\Theta,h} \mathbf W_Q - \mathbf p_{s}\mathbf R_{\Theta,h}\mathbf W_K\rVert \ne \lVert \mathbf p_t \mathbf W_Q - \mathbf p_s\mathbf W_K\rVert$$

</details>


<div style="break-after: page;"></div>

### RoPE

**<u>Rotary</u> Positional Embeddings (RoPE)**, introduced in [_"RoFormer: Enhanced Transformer..."_ (Su et al., 2021)](https://arxiv.org/abs/2104.09864), and now the standard positional embedding, solve the above-mentioned problem by applying the rotation operator <u>after</u> projection matrices by <u>multiplying</u> the resulting vectors instead of adding the positional information.

> "RoPE enables valuable properties, including the flexibility of sequence length, decaying inter-token dependency with increasing relative distances, and the capability of equipping the linear self-attention with relative position encoding
> ...
> RoPE naturally incorporates relative position information through rotation matrix ($R_{\Theta,t-s}^T$) product instead of altering terms in the expanded formulation of additive position encoding when applied with self-attention"
> _**Su et al., 2021**_


<a id="eq-9"></a> <a id="rope-single-query-key"></a>

Applying RoPE to self-attention in softmax for tokens $\tau_t, \tau_s$ as above, one obtains:

$$\mathbf q_t \mathbf k_s^\mathbf{T} = (\mathbf e_t \mathbf W_Q) \underbrace{\mathbf R_{\Theta,t}^\mathbf{T}\mathbf R_{\Theta,s}}_{\text{applied after projection}}(\mathbf e_s\mathbf W_K)^\mathbf{T} = \mathbf e_t \mathbf W_Q \mathbf R_{\Theta,t-s}^\mathbf{T}\mathbf W_K^\mathbf{T} \mathbf e_s^\mathbf{T} \tag{9}$$

Obviously, in such a formulation, relative position information injected into attention scores is invariant wrt. any index and depends only on the offset $o=t-s$.

> _**Note:** The_ $\mathbf R_{\Theta,\cdot}$ _matrix, referred to as a **rotary matrix** in the paper, was introduced in the proof above._


#### Formal description of the rotary operator

Given one token $\tau_i$, it's projection (either query or key) onto $\mathbb R^{1 \times d_{\text{head}}}$ (shorthanded as $\mathbb R^{1 \times d}$)  is transformed by one such operators $\mathbf R_{\Theta,i}$, which is picked up from an indexed tuple of such operators by index $i$ — one from logical position indices $\{p_1,.., i,...,p_L\}$:

$$\left(\mathbf R_{\Theta, p_1}^\mathbf{T},\; \mathbf R_{\Theta, p_2}^\mathbf{T},\; \dots,\; \mathbf R_{\Theta, p_L}^\mathbf{T}\right) \in SO(d)^L$$

<!-- where $\mathbf{R}_{\Theta, \cdot}: \mathbb R^{1\times d} \rightarrow \mathbb R^{1 \times d}$ -->

Each corresponds to sending token's projection vector into a new basis, depending on it's position index, by rotating pairs of coordinates, and each acts differently, according to the formula in [**Eq. 8**](#rotary-op-def-eq): the speed of such rotation is proportional to the token's index $i$. This is written as 

<a id="rope-single-token"></a>

$$\mathop{\mathrm{RoPE}}_i(\cdot):=\mathbf R_{\Theta, i}^\mathbf{T} \in SO(d)$$

> _Note: Transposition is necessary to agree with the denotation introduced above, which takes into account row-like nature of vectors in this post._

<a id="eq-10"></a> <a id="rope-multiple-tokens"></a>

Things complicate when the whole action of RoPE is considered on the sequence of tokens (of length $L$): since mapping rules differ depending on just token's index — that is row indices — it cannot be represented as a matrix. RoPE leaves each row subspace invariant and simply rotates the basis inside row $i$ by $\mathbf{R}_{\Theta, i}^\mathbf{T}$ independently, which is written as direct operators sum:

$$\mathrm{RoPE}_{\mathbf p}(\mathbf X) := \left(\bigoplus_{r=1}^L \mathbf R_{\Theta, p_r}^\mathbf{T}\right)(\mathbf X) = \begin{bmatrix} \mathbf x_1 \mathbf R_{\Theta, p_1}^\mathbf{T} \\ \vdots \\ \mathbf x_L \mathbf R_{\Theta, p_L}^\mathbf{T} \end{bmatrix} \in \mathbb R^{L \times d} \tag{10}$$

<div style="break-after: page;"></div>

##### Complex form of RoPE

<!-- Complex form of ROPE, but it's not necessary to pay attention to it since the L*d action of the operator I'm actually interested into can be described as below, in a fully sufficient way -->

<a id="eq-8-star"></a> <a id="rope-complex-rotation"></a>

If we further treat each diagonal $2\times2$ entry of the matrix representation of each $\mathbf R_{\Theta, i}$ as complex numbers, the $i$-th operator can be rewritten in the complex form as

$$\mathbf R_{\Theta, i} = \mathop{\mathrm{diag}}[\overbrace{e^{\theta_1 i}, \dots, e^{\theta_{d/2} i}}^{\text{complex exponents}}] \in \mathbb C^{d/2\ \times\ d/2} \tag{8*}$$

<a id="rope-complex-multiple-tokens"></a>

and the whole action becomes a single Hadamard product with the phase matrix $(\mathbf \Phi_{\mathbf p})_{r,k} = e^{i \theta_k p_r} \in \mathbb C^{L \times (d/2)}$, where $\mathbf X_{\mathbb C}=\mathbf X\mathop{\mathrm{diag}}([1, i]^T \times d/2)$:

$$\mathrm{RoPE}_{\mathbf p}(\mathbf X_{\mathbb C}) = \mathbf X_{\mathbb C} \odot \mathbf \Phi_{\mathbf p} \tag{10*}$$



<a id="eq-9-star"></a> <a id="rope-matrix-query-keys"></a>
And the joint operation, as described in the [**Eq. 9**](#rope-single-token), applied to the <u>sequence</u> of query and key tokens packed into complex matrices $\mathbf Q_{\mathbb C}$ and $\mathbf K_{\mathbb C}$ can be denoted as:

$$\mathbf Q\mathbf K^\mathbf{T} = \mathrm{Re}\left[\left(\mathbf Q_{\mathbb C} \odot \mathbf\Phi_{\mathbf p_Q}\right)\left(\mathbf K_{\mathbb C} \odot \mathbf\Phi_{\mathbf p_K}\right)^{\dagger}\right] \quad \in \mathbb R^{L\times L} \tag{9*}$$



<div style="break-after: page;"></div>

### LongRoPE

The previous generation of LLMs suffered from limited context windows. Traditional approaches such as fine-tuning on longer texts allowed extending it up to 128k, but further extension up to modern 1M standards faced several obstacles:
- Untrained new position indices (e.g. extending from 4k to 1M would introduce more than 90% new positions).
- Fine-tuning requires very long texts of corresponding length, whose number is limited.
- Most importantly, when extending to extremely long context windows, attention becomes dispersed as probability mass spreads thinly across numerous token positions (while _LongRoPE_ addresses this with empirical attention scaling as described below, it can also be mitigated structurally by **sparse attention** methods such as _Quest_ and _SeerAttention-R_, which restrict softmax to only the most salient KV blocks — discussed in the next section).

Introduced in ["LongRoPE: Extending LLM Context..." (Ding et al., 2024)](https://arxiv.org/abs/2402.13753), **LongRoPE** is a context window extension method that solves these problems by adjusted blending of **positional interpolation and extrapolation**.

<details>
  <summary>
    <b>Algorithm</b>
    <span class="icon"></span>
  </summary>

Consists of the following phases:

0) **Repeated every phase**:
   1) **Positional Extrapolation (position non-uniformity $\hat{n}$)** — the first $\hat{n}$ tokens (positions $0, \dots, \hat{n}-1$) have their frequencies left intact, preserving exact, undistorted **attention sinks** and local syntax in the immediate context window.
   2) **Positional Interpolation (dimension non-uniformity $\lambda_k$)** — for tokens at positions $t \ge \hat{n}$, rescales frequencies $\theta_k$ in the rotary matrix submatrices per each cos-sin $k$-th pair by an individual factor $\lambda_k \ge 1$, $k=\overline{1,d/2}$.
   3) **Monotonicity constraint** $\lambda_k\le\lambda_{k+1}$ ensures higher frequencies remain almost intact while lower frequencies shrink more, allowing more uniform distribution of final frequencies along $2\pi$.
1) **Evolutionary Search (ES) (1)** across tuples of the number of initial token positions that remain unscaled ($\hat{n}$) and the tuple of scaling coefficients $\boldsymbol{\lambda} = (\lambda_k)$:
   1) initial candidates — heuristically defined parameter tuples (e.g. YaRN)
   2) searching for tuples for an intermediate target window of 128k and 256k
   3) fine-tuning the LLM for 1k steps at 256k
2) **ES (2)** of the parameters to extend the fine-tuned model's window $8\times$ up to 2048k tokens without further fine-tuning.
3) **Adjustment phase — ES (3)** — scaling _down_ the fine-tuned 256k model to 4k and 8k to mitigate positional interpolation degradation on short contexts.
4) **Inference mode** dynamically switches found tuples depending on the context length.

</details>

Because these $(\boldsymbol{\lambda}, \hat{n})$ tuples are model-specific, extending a model's window requires running it through this pipeline once. The key takeaway for long-context decoding is that leaving the first $\hat{n}$ positions unscaled protects the exact anchor tokens explored next — see the paper for full experimental details.

### Attention Sinks
**Attention sinks** (described in the [StreamingLLM paper (Xiao et al., ICLR 2024)](https://proceedings.iclr.cc/paper_files/paper/2024/hash/5e5fd18f863cbe6d8ae392a93fd271c9-Abstract-Conference.html)) are specific initial tokens in a sequence (most notably the very first token, such as `<bos>`, or initial punctuation/newline tokens) that consistently receive disproportionately massive attention scores from almost all subsequent tokens across layers, even and especially when those initial tokens carry almost no semantic meaning.

When a query token $\mathbf q_t$ does not need strong information from any specific past content token (i.e., the attention head wants to perform a near-no-op), it still has to put its probability mass somewhere, and the first `NOOP` token (beginning of the sequence) is the most appropriate place as it has no semantic connection to any token in the sequence (that is $\lVert \mathbf v_{\text{sink}}\rVert \approx 0$).

Attention Sinks are especially important in KV cache reduction techniques (sliding window, sparse attention), as dropping them from the KV cache distorts already established softmax distributions when all subsequent tokens lose their softmax dump target and redistribute that probability mass randomly across content tokens.

<div style="break-after: page;"></div>

# Sparse Attention

Block-sparse decoding methods — both **Quest** and **SeerAttention-R** — restrict the softmax computation to only the top-K selected pages or blocks respectively.

**Motivation** 

Previous works demonstrated that a small portion of critical tokens dominates attention scores (which, however, depends strongly on the current query — see [Quest](#quest)) _(and confirmed by authors of both papers overviewed in this section)_. In other words, **attention is inherently sparse**. With context windows extended up to 1-2M tokens ([LongRoPE](#longrope)), efficient long-context inference requires skipping irrelevant KV cache blocks rather than streaming the entire cache from HBM. 

Additionally, as shown in [**Autoregressive KV Cache**](#autoregressive-kv-cache), at decoding step $s \in \{1, \dots, t\}$ the model attends to $t_0 + s$ cached tokens, so both attention FLOPs and KV-cache HBM reads grow **linearly per token**, summing to a **quadratic total cost** over $t$ generated reasoning tokens (with [**GQA**](#gqa) reducing KV-cache memory traffic by a constant factor $g$, while leaving the quadratic scaling intact).

**Block-sparse decoding** mitigates this bottleneck by splitting each decoding step into two stages: 
1. lightweight **block selection** (scoring every cached KV block to pick the Top-$\mathcal{K}$)
2. **sparse attention** computed only over those selected blocks.

Under a **fixed token budget** ($\mathcal{K} B_{KV}$ tokens), sparse attention itself drops to $\mathcal{O}(1)$ per token and $\mathcal{O}(t)$ in total—leaving only the block-selection scan, which shrinks the remaining quadratic coefficient (stage 2) by a factor of $B_{KV}$ (e.g., $16\times$ in Quest or $64\times$ in SeerAttention-R). Under a **constant sparsity ratio** $\rho$, total cost remains $\mathcal{O}(\rho t^2)$, scaled down proportionally to the kept fraction.





## Quest
Introduced in ["Query-Aware Sparsity for Efficient Long-Context LLM Inference" (Jiaming Tang et al., 2024)](https://arxiv.org/abs/2406.10774), **Quest** is a heuristic, training-free sparse attention algorithm that selects relevant KV cache **pages** for a given query based on an upper-bound estimation of attention scores for each page.

> "Quest keeps track of the minimal and maximal Key values in KV cache pages and estimates the criticality of a given page using Query vectors. By only loading the Top-K critical KV cache pages for attention, Quest significantly speeds up self-attention without sacrificing accuracy, [...achieving] up to 7.03× self-attention speedup."
>
> _**Jiaming Tang et al., 2024**_

The algorithm performs two stages outlined above during **decoding** (assuming $B_Q=1$) as follows:

1. **Criticality estimation (upper-bound page scoring):** Quest estimates the criticality of pages by performing element-wise product between the current Query vector $\mathbf q_t$ and both Min Key and Max Key channelwise vectors in each KV cache page. Quest gets the sum of the per-channel maximal value for each page as the page criticality estimation.

    <p>
    <details>
      <summary>
        <b>Derivation of upper bound</b>
        <span class="icon"></span>
      </summary>

    Let's denote min and max vectors as:

    $$\forall p\in \text{KV Cache pages}: \ p\mapsto \ \mathbf m^p :=  \mathop{\mathbf{min}}\limits_{j \in p}\mathbf k_j,\ \mathbf{M}^p :=  \mathop{\mathbf{min}}\limits_{j \in p}\mathbf k_j \ \in R^{T_{KV} \times d_{\text{head}}}$$

    Because coordinates of the current query vector $\mathbf q_t$ can be negative, multiplying element-wise by both bounds and taking the per-channel maximum guarantees an upper bound on the highest possible attention logit inside page $p$:

    $$U_p = \sum_{c=1}^{d_{\text{head}}} \max \left(q_{tc}\cdot m_c^p,\ q_{tc}\cdot M^p_c\right) \ge \max_{j \in p} \mathbf q_t \mathbf k_j^\mathbf{T}$$

    </details>

2. **Sparse attention:** Exact attention is computed between the query vector $\mathbf q_t$ and only the selected Top-$\mathcal K$ KV cache pages (where $\mathcal K$ equals the token budget divided by page size, e.g., $4096 / 16 = 256$ pages).

> _Note:_ Due to low attention sparsity in the first two decoder layers, Quest is applied only from layer index $\ge 2$. Furthermore, because [Attention Sinks](#attention-sinks) attract massive logits for every query, the initial page naturally scores near the top of $U_p$ (and implementations typically pin both the first sink page and the latest active page unconditionally).

### Arithmetic Intensity and Speedups

In the **long-context regime**, Quest does **not** actually increase attention's arithmetic intensity. Instead, **Quest speeds up memory-bound decoding by shrinking total HBM bytes read** by the factor:

$$\frac{T_{KV} + B_{KV}\mathcal K_U}{L_{KV}} = \frac{1}{B_{KV}} + \frac{\mathcal K_U}{T_{KV}}$$

*(and total attention FLOPs by* $\frac{1}{B_{KV}} + \frac{\mathcal K}{T_{KV}}$*), which also pushes the weight-bound vs. KV-cache-bound crossover far further out into the long-context regime than dense [FlashAttention-2](#fa2-intensity-analysis)*.

<details>
  <summary>
    <b>Derivation</b>
    <span class="icon"></span>
  </summary>

Fused into [PA](#pagedattention) and combined with [GQA](#gqa) ($g>1$), batched inference and speculative decoding ($B_Q>1$), and $t_0+t \approx T_{KV} B_{KV} =: L_{KV}$, where $T_{KV}$ is the **number of pages** in PagedAttention, $B_{KV}$ is the **page size** (tokens per page), $\mathcal K$ is the number of Top-K pages selected per query head (e.g., $256$), and $d = H \cdot d_{\text{head}}$:

$$\alpha \propto \frac{\overbrace{B_Q(T_Q\ b)(\overbrace{T_{KV} \ d}^{\text{min/max}} +\overbrace{H\ T_{KV} \log{\mathcal K}}^{\text {top-K page sel.}} )}^{\text{criticality est.}} + \overbrace{B_Q(T_Q\ b)(B_{KV} \mathcal K) \  d}^{\text{PA + FA-2 attn.}}\ \  +\ B_Q(T_Q\ b) d^2 (1+g^{-1})}{\ \ \ \ \ \ \ \underbrace{g^{-1} (T_Q\ b)\ T_{KV}\ d}_{\text{minmax }\times \text{ each page}} \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ + \underbrace{\underbrace{g^{-1} (T_Q\ b)(B_{KV} \mathcal K_U)  \  d}_{\text{Top-K cache blocks}} + B_Q(T_Q\ b)\ d}_{\text{attn. throughput}} + d^2 (1+g^{-1})}$$

Given $\log \mathcal K \ll d_{\text{head}}$, top-K selection term is absorbed by min/max computation term. Further simplification yields:

$$\alpha \propto B_Q(T_Q b)\  g \cdot \frac{T_{KV} + B_{KV}\mathcal K + d(1+g^{-1})}{(T_Q b)(T_{KV} + B_{KV}\mathcal K_U + \underbrace{B_Q g}_{\text{negl. } Q\rightarrow O}) + d(1+g)}$$

Assuming $Q \rightarrow O$ input/output is negligible ($B_Q g \ll T_{KV} + B_{KV}\mathcal K_U$), this splits into two regimes:

- **Short context (projection weight-bound)**: $d(1+g) \gg (T_Q b)(T_{KV} + B_{KV}\mathcal K_U)$:

$$\alpha \propto B_Q\  T_Q\  b$$

>*(In practice, whenever* $T_{KV} \le \mathcal K$*, Quest cannot prune any pages and is bypassed in favor of dense FA-2.)*

- **Long context (KV-cache / metadata-bound)**: $d(1+g) \ll (T_Q b)(T_{KV} + B_{KV}\mathcal K_U)$:

$$\alpha \propto B_Q g \cdot \frac{T_{KV} + B_{KV}\mathcal K}{T_{KV} + B_{KV}\mathcal K_U}$$

  This further splits into two sub-regimes:
  - **Fixed Top-K budget** — minmax metadata scans dominate: 

  $$T_{KV}\rightarrow \infty\ \ \ \ \implies \alpha \propto B_Q\ g$$

  - **Fixed sparsity ratio** — sparse KV loads dominate: 
  
  $$\mathcal K /T_{KV} \gg 1/B_{KV} \implies \alpha \propto B_Q\ g\ \frac{\mathcal K}{\mathcal K_U}$$

</details>
<p>

<a id = "quest-flaws"></a>

This highlights two fundamental limitations of Quest:
1) Under [GQA](#gqa), independent per-head page selection incurs the $\mathcal K_U / \mathcal K$ union penalty in HBM reads. Arithmetic intensity drops because $g$ query heads sharing one physical KV head independently pick different Top-K pages, forcing the kernel to load the **union** of their pages (of size $\mathcal K_U \in [\mathcal K, \min(T_{KV}, g\mathcal K)]$) from HBM.
2) Channel-wise min/max box is a **loose, training-free heuristic** — a single outlier token or channel in a page inflates $U_p$ and causes false positives. [SeerAttention-R](#seerattention-r) directly addresses both by replacing the heuristic with a learned `AttnGate` that pools query heads per GQA group into one unified block mask.


<div style="break-after: page;"></div>

### PagedAttention (vLLM TritonAttention kernel v1) + Quest

Because PagedAttention decouples logical positions from physical HBM frames via `block_table`, integrating Quest requires **zero copying of the KV cache**: Stage 1 simply filters `block_table` down to the top-K physical page indices before handing it to the paged attention kernel. In the `repeat_interleave(g)` step **GQA** query heads diverge into separate page selections (producing $\mathcal K_U > \mathcal K$).


<details>
  <summary>
    <b>Pseudocode</b>
    <span class="icon"></span>
  </summary>

```python
# input: query <- query vector of t-th generated token
# Ref: https://github.com/vllm-project/vllm/blob/main/vllm/v1/attention/backends/triton_attn.py
@dataclass
class QuestSparseAttention(TritonAttentionImpl):
    # Per-page key bounds: shape [num_pages, num_kv_heads, 2, head_dim] (0=min, 1=max)
    cache_meta: torch.Tensor | None = None
    topK: int = 256  # number of KV pages kept per query (e.g., 256 pages * 16 tokens = 4096 tokens)

    def update_minmax(self, page_id: int, new_key: torch.Tensor) -> None:
        """Update channel-wise min/max keys when a new token is appended to `page_id`."""
        # new_key: [num_kv_heads, head_dim]
        self.cache_meta[page_id, :, 0, :] = torch.minimum(self.cache_meta[page_id, :, 0, :], new_key)
        self.cache_meta[page_id, :, 1, :] = torch.maximum(self.cache_meta[page_id, :, 1, :], new_key)

    def select_critical_pages(self, query: torch.Tensor, block_table: torch.Tensor) -> torch.Tensor:
        """
        Stage 1: Estimate upper-bound logit per page and return Top-K physical page IDs.
        query:       [num_q_heads, head_dim] (single decode token, B_Q = 1)
        block_table: [num_logical_pages] -> physical page IDs for this sequence
        """
        # Gather min/max keys for this sequence's active pages: [num_pages, num_kv_heads, head_dim]
        m = self.cache_meta[block_table, :, 0, :]
        M = self.cache_meta[block_table, :, 1, :]

        # Under GQA, repeat KV metadata to align with query heads (g = num_q_heads // num_kv_heads)
        g = query.shape[0] // m.shape[1]
        m, M = m.repeat_interleave(g, dim=1), M.repeat_interleave(g, dim=1)

        # Upper bound per (page, q_head): U_p = sum_c max(q_c * m_{p,c}, q_c * M_{p,c})
        q = query.unsqueeze(0)  # [1, num_q_heads, head_dim]
        upper_bounds = torch.maximum(q * m, q * M).sum(dim=-1)  # [num_pages, num_q_heads]

        # Top-K logical page indices per query head (largest scores first)
        k = min(self.topK, block_table.shape[0])
        _, topk_logical = torch.topk(upper_bounds, k=k, dim=0, largest=True)

        # Map back to physical HBM page IDs without copying KV cache
        return block_table[topk_logical]  # [k, num_q_heads]

    def forward(self, layer_idx: int, query: torch.Tensor, key: torch.Tensor,
                value: torch.Tensor, kv_cache: torch.Tensor,
                block_table: torch.Tensor, **kwargs):
        # Always update min/max metadata for the current active page
        self.update_minmax(block_table[-1].item(), key)

        # Quest skips the first two layers (indices 0, 1) due to low attention sparsity
        if layer_idx >= 2:
            # Stage 2: Pass only Top-K physical page IDs to paged FlashAttention (zero KV copy)
            block_table = self.select_critical_pages(query, block_table)

        return super().forward(layer_idx, query, key, value, kv_cache,
                               block_table=block_table, **kwargs)
```

</details>

<div style="break-after: page;"></div>

## SeerAttention-R

Introduced in [Yizhao Gao et al., 2025](https://arxiv.org/abs/2506.08889), **SeerAttention-R** is a sparse attention framework designed to speed up long decoding in reasoning models using a lightweight, self-distilled gating adapter. <u>These gates are trained to catch the most important KV blocks corresponding to model's actual activations of KV cache.</u> The new framework directly refines the architecture of [SeerAttention](https://arxiv.org/abs/2410.13276), specialised on prefill, for autoregressive decoding. 
<!-- > "*SeerAttention* was originally designed to improve *prefill* efficiency by <u>selectively activating important attention blocks through a lightweight, self-distilled attention gating mechanism at post-training time</u>. _SeerAttention-**R**_ retains the core design of self-ditilled attention sparsity and introduces modifications to support efficient decoding... [it]" -->
> "SeerAttention-R can be integrated into any standard transformer-based pretrained model by adding the learnable gate to the attention layer, without fine-tuning original model parameters."
> **Yizhao Gao et al.**


Fixes Quests flaw (<a id = "quest-flaws"></a>) under GQA ...
### Original Seer Attention

### Architecture 

#### Attention Gates
**Attention Gate (AttnGate)** is a core architectural element, that dynamically activates sparse blocks in attention computation for efficient long-context prefilling (a) or decoding (b), as described on the figure below. 

<img  style="display: block; max-width: 70%; height: auto; margin-inline: auto;" src="https://github.com/microsoft/SeerAttention/raw/main/assets/seerattention-r.png">

The inputs are tensors Q and K before positional embeddings, denoted as $\mathbf K_{\text{nope}}, \mathbf Q_{\text{nope}}$. These tensors - K and, in case of **SeerAttention**, Q - are compressed (pooled) in the sequence dimension per block number of tokens. The tensors are then passed through two newly added linear layers, which serve as learnable parameters in the AttnGate. <u>The major difference between SeerAttention and **-R** is that the former compresses tensor Q, while the latter doesn't</u> (in order to accomodate autoregressive decoding process with $B_Q := 1\equiv T_Q$).

> Since the number of heads is kept untouched in K branch of AttnGate, the final output of AttnGate will be key-value heads, achieving a **shared decision of sparsity in a group**, which directly fixes [one of Quest flaws](#quest-flaws).

With the following <u>in-gate</u> positional embeddings (see [**RoPE**](#rope)), matrix-multiplication and softmax operation similar to standard attention, the AttnGate then generates the 2D block-level attention score estimation. Based on the output, we can selectively activate blocks with higher scores while skipping the rest (_"sparsification"_).

> Positional embeddings: Given that the branch is compressed along the sequence dimension, the position index is assigned to the initial token of each block. In our experiment, we found that the use of positional embedding in AttnGate can consistently achieve better accuracy compared to the design without positional embedding.


<details>
  <summary>
    <b>Formal description</b>
    <span class="icon"></span>
  </summary>

_AttnGate_ in **SeerAttention-R** operates on a given ($\char35 \gamma$-th out of $G$) query group $\mathbf Q_{\text{nope}}  \leftarrow \mathbf Q^{\char35 \gamma}_{\text{nope}} = [\mathbf Q^{\char35 \gamma : 1}_{\text{nope}},...,\mathbf Q^{\char35 \gamma : g}_{\text{nope}}] \in \mathbb R^{g \times B_Q \times d_{\text{head}}}$ and corresponding key head $\mathbf K_{\text{nope}} \leftarrow \mathbf K^{\char35 \gamma}_{\text{nope}}$, with $B_Q\equiv 1$:

<!-- Here i is used to reflect FA2 notation tradition, while t can be used instead (right?)-->

$$\mathbf Q_{\text{gate}}\equiv \mathbf Q_{\text{gate}}(i)  =\overbrace{ \mathop{\mathrm{RoPE}} (\underbrace{\mathbf W_{\text{gate}}^{Q}}_{d_{\text{gate}} \times (g \cdot d_{\text{head}}) } \mathop{\mathrm{reshape}}\limits_{(g\cdot d_{head}) \times 1} \underbrace{\mathbf Q_{\text{nope}, i}}_{g\times 1 \times d_{\text{head}}})}^{\text{original paper notation}} \equiv \overbrace{\mathbf Q^{\text{reshap.}}_{\text{nope}}  \mathbf W_{\text{gate}}^Q   \mathbf R^T_{\Theta_{\text{gate}}, i} \ \in \mathbb R^{T_Q \times d_{\text{gate}}}}^{\text{fixed not.: operators are transposed and act on the right}} $$

$$\mathbf K_{\text{gate}} = \mathop{\mathrm{RoPE}} \left(\mathbf W_{\text{gate}}^K \mathop{\mathrm{concat}}  [\underbrace{\mathop{\mathbf{max}}(\mathbf K_{\text{nope}}), \mathop{\mathbf{min}}(\mathbf K_{\text{nope}}), \mathop{\mathbf{avg}}(\mathbf K_{\text{nope}})}_{\text{channel-wise pooling over blocks }B_{KV}\times d_{\text{head}}}] \right) \equiv \mathbf K^{\text{pool.}}_{\text{nope}}  \mathbf W_{\text{gate}}^K   \mathbf R^T_{\Theta, \circ} \in \mathbb R^{T_{KV}\times d_{\text{gate}}}$$

where $\mathbf Q^{\text{gr.}}_{\text{nope}} \in \mathbb R^{g \times B_Q \times d_{\text{head}}}$ - a tensor of query-projections from one group sharing same K and V heads, which is then reshaped into form $(g\cdot d_{\text{head}}) \times B_Q \equiv (g\cdot d_{\text{head}}) \times 1$, further fed to aggregation operator $\mathbf W^Q_{\text{gate}}\in \mathbb R^{(g\cdot d_{head}) \times d_{\text{gate}}}$, which allows to use identical attention sparsity choices; and pooling operations $\mathbf{min, max, avg}$ are defined as follows:

$$ \mathbb R^{T \times C} \ni \mathop{\mathbf{pool}}(\mathbf X) = (\mathop{\mathrm{pool}(\mathbf X_{B\cdot i: B\cdot (i+1), \ c})})_{i, c}^{T,C}, \ \ X \in \mathbb R^{L \times C}, \mathop{\mathrm{pool}}\in \{\mathop{\mathrm{min, max, avg}}\} $$

which are then concatenated and fed to $\mathbf W^K_{\text{gate}} \in \mathbb R^{T_{KV} \times 3d_{\text{gate}}}$. RoPE is defined by block-diagonal operator $\mathbf R_{\Theta_{\text{gate}}, }$ [as before](#rope), where set of frequencies is $\Theta_{\text{gate}} = \{\theta_k\}_{k=1}^{d_{\text{gate}}/2}$.

Finally, score indices are determined by feeding Q and K outputs to the standard attention formula ([**Eq. 0**](#eq-0)).

In total there are $G$ such gates, and correspondingly $2G$ trainable weight matrices $\mathbf W^Q_{\text{gate}},\mathbf W^K_{\text{gate}}$.
</details>
<p>

**In the distillation process**, the AttnGate are trained to mimic the 2D block sparse distribution using the ground truth generated by the original pretrained model. This self-distillation training is efficient as the original model weights are frozen. In this way, it brings accurate sparse attention to pretrained full-attention models without costly fine-tuning or pre-training. Powered by customized block-sparse flash attention kernels, SeerAttention achieves supreme accuracy-efficiency tradeoff in downstream long-context benchmarks

####
###
### Inference
-R only updates its K Compression Cache once every B_K = 64 newly generated tokens, and always forces the last incomplete KV block to be selected so recent tokens are never missed.


# Further Optimizations
Speculative decoding, ...
# Complete Puzzle
diagram


PagedAttn + GQA + -> FA || Seer 
RoPE - LongRoPE - SeerAttn
# References & Further reading
References to the papers or other sources whose ideas were represented during the course of this blog-post were given in the sections where they were introduced.

The following blog-posts provide a systematic introduction to the context of this blog-post and served as inspiration when I was writing this post, so a reader is encouraged to review them to grasp a deeper or broader understanding of the topic:

0. [**KV Cache & Flash Attention**](https://kvcache.cobanov.dev/), a blog by Mert Cobanov. This is a <u>high-level overview</u> of LLM inference optimisation techniques with nice visualisations.
1. [**Transformer Inference Optimization Toolset**](https://astralord.github.io/posts/transformer-inference-optimization-toolset/), _AstraBlog_/Aleksandr Samarin. This is <u>in-depth review</u> which covers GPU architecture, **arithmetic intensity** of attention computations, **Flash-Attention** and other attention techniques and their arithmetic memory-access/FLOPS tradeoffs.
