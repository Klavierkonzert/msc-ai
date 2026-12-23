# Exact, Long and Seer Attention

**Keywords**: _Long cotext, LLM inference, Decoding, Masked Self-Attention, KV Cache, QGA, PagedAttention, FlashAttention, RoPE, LongRoPE, Sparse Attention, Quest, SeerAttention-R._


#### Contents
- [Exact Attention Optimisation](#exact-attn)
- [Long Context](#long-context)
- [Sparse Attention - SeerAttention-R](#sparse-attention)



<a id="exact-attn"></a>

# Introduction - Exact Attention Optimisation

This section introduces modern approaches to **Exact Attention** used in LLMs from very basics. A prepared reader is may freely skip this section, however it can be useful to consult as the introduced notations will be used across the whole post.
## Attention

Given an input prompt sequence of length $t_0$, **LLM inference** in **decoders** tracks two phases:

0. **Prefilling** - the phase right before generating the first output token, which constructs KV cache out of prompt tokens, employing casual **masked self-attention**. Prompt tokens are mapped to the key, query and value projections (stacked into matrices $\mathbf{Q}_0, \mathbf{K}_0, \mathbf{V}_0 \in \mathbb{R}^{t_0 \times d}$). Since the whole sequence is already known, attention is calculated **in parallel** as the whole bulk. $K_0$ and $V_0$ are then kept in GPU memory (HBM) so that they don't have to be recomputed again, while query matrix $\mathbf{Q}_0$ is discarded. _In encoder-decoder architectures this step also includes *cross-attention*_. Finally, the last token is fed to the model's head to sample the first token. The next tokens's key and value representations are appended to $\mathbf{K}_0, \mathbf{V}_0$.

1. **Decoding**: a newly output token $\tau_t$ attends to keys and values $\mathbf{K}_t, \mathbf{V}_t$ of the processed sequence so far (**_prefix_**), indexed from $-t_0$ to $t$, and the next token $\tau_{t+1}$ is sampled. The autoregressive nature of this phase is exactly what makes it difficult to parallelize, in contrast to other attention layers, and one cannot simply calculate attention for the whole sequence. 

For the given sequence, composed of prompt tokens (whose $K,V$ projections are cached) and appended newly generated output tokens, attention is calculated as follows:

$$\displaystyle Attn(t) = \text{softmax}\left(\mathbf{Q K^T}{\sqrt{d^{-1}}}\right)\mathbf{V} \in \mathbb{R}^{t \times d}\tag{0}$$

_For simplification, $\sqrt{d^{-1}}$ is dropped in exponents in all the derivations below._

In decoding phase these autoregressively filled matrices $\mathbf{Q}\equiv\mathbf{Q}_{t}\in \mathbb{R}^{t \times d};\ \mathbf{K}\equiv\mathbf{K}_{t},\ \mathbf{V}\equiv\mathbf{V}_{t}\in \mathbb{R}^{(t+t_0) \times d}$ are query-, key- and value-projection vectors (packed into matrices rowwise) respectively assembled at timestep $t$ of the decoding process, and $t_0$ is the length of the prompt sequence, $d$ - dimension of input tokens' embeddings.

In modern _long reasoning_, LLMs predominantly drop explicit cross-attention layers in favour of concatenating everything into one long prompt, which cached attention keys and values' vectors are kept in HBM and read with a significant latency as opposed to on-chip memory (SRM). That's why accelerating GPU's access to self-attention values is crucial.

### Multi-Head Attention

In standard **Multi-Head Attention (MHA)**, tokens embeddings are split across $H$ projection heads of decreased dimension ($d_{\text{head}}=d/H$), which execute attention pass-through independently in parallel and are concatenated afterward and translated into an aggregated attention using a learnable matrix (of size $H\times d_{\text{head}}$). Since we focus mainly decoder models, MHA receives $Q\equiv K$ as input for each head, and hence we call it **multi-head self-attention**.

What is important in the context of this blog-post is that $H$ scales as model size increases, which allows for parallel sampling during decoding beneficial for efficient attention computations ([see Flash Attention](#tile-traversal)).

_Unless stated otherwise, **Eq. (0)** and all subsequent derivations describe a single attention head. At the same time, wherever cross-head structure matters, <!-- — specifically in GQA and SeerAttention-R's group-shared sparsity —--> it will be discussed explicitly. When it's necessary, $d_{\text{head}}$ and $d$ will be distinguished._

## Autoregressive KV Cache

Natural fix to this problem is to cache intermediate results, reused at every step when a newly generated token queries cached values, during decoding phase.

<a id="eq-1"></a>

Let $\mathbf{a}_t=\text{softmax}\left(\mathbf{q}_t \mathbf{K}_{t}^\mathbf{T}\right)\mathbf{V}_{t} \in \mathbb{R}^{1\times d}$ - attention computed for the newly generated token $\tau_t$ at timestep $t$, and $\mathbf{q}_t,\ \mathbf{k}_t,\ \mathbf{v}_t$ - its query, key and value projections of $\tau_t$. One can clearly decompose masked self-attention as follows:

$$Attn(t) = \text{softmax}\left(\mathbf{Q}_{t} \mathbf{K^T}_{t} \right)\mathbf{V}_{t} = \begin{bmatrix}
    Attn(t-1)\\
    \mathbf{a}_t
\end{bmatrix} 
\tag{1}$$


<a id="last-row-attention"></a>
<a id="eq-2"></a>

In its turn, the last row is decomposed as

$$\mathbf{a}_t \equiv
    \text{softmax}\left(\mathbf{q}_t  \begin{bmatrix} \mathbf{K}_{t-1}^\mathbf{T},\ \mathbf{k}_t^\mathbf{T} \end{bmatrix}\right)
    \begin{bmatrix}
    \mathbf{V}_{t-1} \\
    \mathbf{v}_t
\end{bmatrix}
\tag{2}
$$

Since attention of the previous $i<t$ tokens does not change, it suffices to calculate only this attention vector at each step, while appending key- and value-projections of the last token to KV cache $(K_t, V_t)$. This fact will be widely used in the further derivations. As the result, the whole computation complexity decreases from $\mathcal{O}(N^2)$ to $\mathcal{O}(N)$, where $N$ is final sequence length — however, at the cost of keeping accumulated cache in HBM. As soon as the prefix value is small this is not a problem, but for large token contexts it becomes a dominant constraint both in terms of size and access speed to the memory.



<div style="break-after: page;"></div>

## Arithmetic intensity and What Is Being Optimised
<!-- or Arithmetic Intensity of Loading GPU and HBM -->
Modern GPU hardware has computational capacity orders of magnitude higher than the memory bandwidth. This allows efficient parallel attention computations, e.g. in cross-attention, but becomes a bottleneck in autoregressive decoding, where the data have to travel back and forth from HBM to SRAM/registers (**bandwidth bound**). This necessitates various optimisations and modifications of self-attention calculations, all of which will try to reduce at the first place memory overheads. To properly describe how effectively this can be done one could employ the notion of <u>**arithmetic intensity**, defined as number of arithmetic operations per byte of memory access required to run the computation</u>:

$$\alpha=\frac{\text{\#FLOPS}}{\text{\#bytes}} \tag{3}$$

Applied to **[Eq. 2](#eq-2)** (computing the attention for a single query vector against a sequence), and then summed up for tokens $1,...,t$, this yields 

$$\alpha\propto\frac{\overbrace{(t_0t+t^2/2)d}^{\text{attn.}} \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \  \ \ \ \ \ \ + \ \ \ \ \ \ \ \ \ \overbrace{td^2}^{\text{proj. } \mathbf W^{Q,K,V}\text{/head * H heads}}}{\underbrace{(t_0t+t^2/2)d}_{\text{KV cache}}\ \ \ \ \ +\underbrace{(t_0t+t^2/2)H}_{\text{attn. scores} \times \text{H heads}}+\underbrace{td^2}_{\text{proj. weights } \mathbf W^{Q,K,V}}} \equiv \frac{(t_0+t/2)d\ \ \ \ +\ \ d^2}{(t_0+t/2)(d+H)+d^2}<1$$

During the course of current discussion this is a target function that has to be **maximised**.

Since modern GPUs highly specialise in matrix-computations (by employing tensor cores), their maximal theoretical performance (FLOPS) is tied to matrix operations (`matmul`), and it's crucial for maximising arithmetic intensity to reduce the number of `non-matmul` operations. This is done by...

<details>
  <summary>
    <b>Spoiler</b>
    <span class="icon"></span>
  </summary>     

  attacking the terms in the expression above from different sides, as described in related chapters:
  - **Operator fusion** ([FlashAttention](#flashattention)) eliminates $(...)H$ by cutting off intermediate HBM traffic
  - [GQA](#gqa) raises $\alpha$ up to $g$, which can be even increased by batching or speculative decoding (as discussed [later](#tile-traversal))
  - [Sparse Attention](#sparse-attention) targets $td$ by selecting important KV cache chunks to load, while offloading the rest somewhere.

</details>
<p>

Once we're close to our peak teraflops, we are considered to be **compute bound**, but this is out of the scope of the current discussion.

> For detailed motivation see this blog [Making Deep Learning Go Brrrr From First Principles](https://horace.io/brrr_intro.html), and for further derivations and calculations see [first chapters in this blog](https://astralord.github.io/posts/transformer-inference-optimization-toolset/#arithmetic-intensity-vs-opsbyte). 

<div style="break-after: page;"></div>

## Optimization of KV Cache Structure
### GQA

**Grouped query attention** ([Ainslie et al., 2023](https://arxiv.org/abs/2305.13245)) divides query heads into $G$ groups, each of which shares a single key head and value head, thus substantially decreasing memory requirements associated with KV cache during decoding while preserving near-optimal quality.

Given $H$ query heads, the number of key-value heads is defined as $G=H/g$, where $g$ - number of query heads in each group corresponding to one key-value pair, while the dimension of key-value heads is still same as of query heads - $d/H$. If $g=1$, GQA turns into MHA. The larger the group size, the less memory it's necessary to allocate for KV cache - however, at the cost of decreased quality of attention approximation. Since larger models relatively less suffer from memory bandwidth overhead while scaling $H$ as model size increases, GQA scales arithmetic intensity of attention as 

<!-- check this expression and elaborate derivation & importance for scaling models -->

$$\alpha\propto\frac{(t_0t+t^2/2)d \ \ +\overbrace{d^2 + (H/g) (dd/H)}^{\text{\ \ proj. : } \mathbf W^Q \ \ \ \ +\ \ \ \ \ \mathbf W^{K,V}\ \ \ \ \ \ \ \ \ }}{\underbrace{(t_0t+t^2/2)d/g}_{\text{reduced cache}}+{tH}+\underbrace{d^2 + d^2/g}_{\text{weights: } \mathbf W^Q \ +\ \mathbf W^{K,V}}} \equiv \frac{(t_0+t/2)d\ \ \ +\ \ \ d^2(1+g^{-1})}{(t_0+t/2)(dg^{-1} + H) + d^2(1+g^{-1})}\approx g\ \ \ |\ \ \  t\gg \max(t_0,d,g,H)$$ 

<!--set 50 or 70% size -->
<img src="https://arxiv.org/html/2305.13245v3/images/gmq_architecture.png">
<p align="center">Grouped query attention scheme illustrated for $g=2$ and $H=8$. Illustration from the original paper.</p>



<div style="break-after: page;"></div>

### PagedAttention

The default way of allocating KV Cache is using a contiguous bulk of HBM memory. However, there are two problems that arise:
1) Multiple sequences generated at once (in **parallel decoding** or **beam search**) usually have different length in the same batch, that can share some of the KV cache (e.g. context). In such the case sharing memory is at least inpractical, if not infeasible, if it's stored in separate contiguous spaces.
2) KV cache grows and shrinks dynamically as a model generates new tokens, the sequence length $t$ is not known apriory, which becomes a problem on large scale (e.g. 1M tokens).

**PagedAttention**, introduced in [Kwon et al., 2023](https://arxiv.org/abs/2309.06180) along with the implementing engine _vLLM_, translates the idea of paging virtual memory in operating systems onto KV cache by splitting it into _logical blocks_ ("pages"), each of which can contain the attention keys and values of a fixed number of tokens. These blocks are stored in a small page table which maps to the _physical blocks_ ("frames") onto which HBM is split into (e.g. 16 tokens each). The allocation is performed by a _block engine_ in non-contiguous manner.

New tokens grow the page table by appending another block. A finished sequence returns all of its blocks to a free list. The attention kernel takes the page as an extra niput and gathers corresponding K/V blocks.

> "KV cache is managed as in OS’s virtual memory: one can think of blocks as pages, tokens as bytes, and requests as processes. This design alleviates internal fragmentation by using relatively small blocks and allocating them on demand. Moreover, it eliminates external fragmentation as all blocks have the same size. Finally, it enables memory sharing at the granularity of a block, across the different sequences associated with the same request or even across the different requests."
> _**Kwon et al., 2023**_

A great interactive visualisation and code of paged KV cache is available [here](https://kvcache.cobanov.dev/#paged).


<div style="break-after: page;"></div>

## FlashAttention
**FlashAttention (FA)** is an attention implementation kernel, introduced in [Dao et al. (2022)](https://arxiv.org/abs/2205.14135), provides further optimization by making attention algorithm IO-aware by accounting read-write overhead between different GPU memory layers (SRAM, HBM).

The core idea - to [**tile the matrices**](#blocked-computation), keep intermediate values in fast on-chip memory (SRAM, registers) and compute attention block by block, while [**accumulating softmax**](#online-softmax) statistics gradually. This moves overhead from attention computations to KV cache access. 

The algorithm is based on three optimization techniques build upon each other. 

<a id="online-softmax"></a>

### 1. Online SoftMax

The algorithm, presented in [Milakow and Gimelshein (2018)](https://arxiv.org/abs/1805.02867), is allows to reduce the exponents recomputation in the **robust softmax** formula by storing running maximum score and sum of exponents, while updating when necessary.

<details>
  <summary>
    <b>Formally</b>
    <span class="icon"></span>
  </summary>

For masked self-attention, given timestep $t$, the last $t$-token queries keys and aggregates values as follows:

$$\displaystyle\text{softmax}\left(\mathbf{q}_t  \mathbf{K}_{t}^{\mathbf T}\right) 
= \frac{\mathop{\mathbf{exp}}(\mathbf{q}_t  \mathbf{K}_t^\mathbf{T})}{\displaystyle\sum_{j=-t_0}^t \exp(\mathbf{q}_t  \mathbf{k}_{j}^\mathbf{T})}
\equiv \overbrace{\frac{\mathop{\mathbf{exp}}(\mathbf{q}_t \mathbf{K}_t^\mathbf{T} - m_t \ \mathbf{1}_{1\times t})}{\underbrace{\sum_{j=-t_0}^t \exp(\mathbf{q}_t  \mathbf{k}_j^\mathbf{T} - m_t)}_{l_t}}}^{\text{robust softmax: subtr. max score}}\equiv
\equiv \frac{\mathop{\mathbf{exp}}(\mathbf{q}_t  \mathbf{K}_t^\mathbf{T} - m_t \ \mathbf{1})}{l_{t-1} \underbrace{\exp(m_{t-1}-m_t)}_{\text{rescaling the sum}} + \exp(\mathbf{q}_t \mathbf{k}_t^\mathbf{T} - m_t)} \in \mathbb{R}^{1\times (t+t_0)} \tag{4}
$$

where here and below bold $\mathop{\mathbf{exp}}: \mathbb{R}^{1\times t} \rarr \mathbb{R}^{1\times t}$ exponentiates each input row-vector's entry independently; $\mathbf{1}\equiv\mathbf{1}_{1\times t}$ is a row-vector of ones; $m_t$ is a recursively updated maximum attention score, introduced for numerical stability (to prevent overflow):

$$m_t := \max(m_{t-1}, \mathbf{q}_t  \mathbf{k}_t^\mathbf{T}),\ m_0:=-\infty$$ 

and $l_t$ is a recursively updated sum of exponents, $l_0:=0$. Both statistics are scalar numbers, which can be updated in parallel. This algorithm does not change calculation complexity, but decreases number of accesses to HBM [at each step $t$] from $4(t+t_0)$ to $3(t+t_0)$ during decoding, while leaving space complexity unchanged.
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

$$\displaystyle \mathbf{a}_t = \frac{\overbrace{\displaystyle\sum_{j=-t_0}^{t} \exp(\mathbf{q}_t \mathbf{k}_{j}^\mathbf{T}) \mathbf{v}_j}^{\text{running weighted sum (not norm.)} \mathbf v^*_t}}{\underbrace{\displaystyle\sum_{j''=-t_0}^t \exp(\mathbf{q}_t \mathbf{k}_{j''}^\mathbf{T})}_{\text{ not normalized } l_t}} \equiv \frac{\mathbf{v^*}_{t-1}\overbrace{\exp(m_{t-1}-m_t)}^{\text{rescaling old } \mathbf{v^*}} +\exp(\mathbf{q}_t\mathbf{k}_t^\mathbf{T} - m_t)  \mathbf{v}_t }
{\underbrace{{l_{t-1} \exp(m_{t-1}-m_t)+ \exp(\mathbf{q}_t \mathbf{k}_t^\mathbf{T} - m_t)}}_{\text{same trick as above}}}= \frac{\text{updatable } \mathbf{v^*}_t}{\text{updatable } l_t}\ \ \tag{5}$$

<!-- overbrace exp qk-m_t as p - will be used later -->

Where the sum in the numerator $\mathbf{v^*}_t \in \mathbb{R}^d,\ \mathbf{v^*}_0:=\mathbf{0}$ is calculated recursively, and $l_t,\ m_t$ are calculated in the same manner as above; division $\mathbf v^*_t/l_t$ is performed at the end.

By storing the sum $\mathbf{v^*}_t$ in on-chip memory, this attention algorithm never fully materialises the matrices, requiring only $\mathcal{O}(\log t)$ memory _wrt. sequence length_ to store an additional index into the list of queries, as opposed to $\mathcal{O}(t^2)$ of standard calculation. Since all the intermediate parts of the matrix $\mathbf{v^*}_{(\cdot)}$ are forgotten at the course of summation, authors apply checkpointing of the gradients to the summing function to furher reuse them in the backpropagation pass.

</details>

In modern **attention kernels**, e.g. in **Flash attention** family, the operations of updating stored intermediate results ($l_t$, $m_t$ and $\mathbf{s}_t$) are fused with matrix multiplications inside kernels to fully utilize GPU gates.

<a id="blocked-computation"></a>

### 3. Blocked Computation
Each output row of attention only needs a corresponding row of $Q$ matrix and all $K, V$  (see [**Eq. (2)**](#last-row-attention)), thus one could split these matrices into blocks and iterate over blocks: load one $Q$ block and one $K/V$ block into SRAM, compute intermediate scores, accumulate the output partially and repeat.

<u>The algorithm</u> is precisely described and illustrated [in this blog](https://astralord.github.io/posts/transformer-inference-optimization-toolset/#flashattention). The purpose of this subsection expanded below is to make described relationships more explicit by building parallels with the much simpler algorithm for lazy attention [above](#lazy-attention). _The algorithm presented below represents the second version of Flash Attention (FA-2)._

<details>
  <summary>
    <b>Detailed derivation</b>
    <span class="icon"></span>
  </summary>

Firstly, matrices are blocked as follows:

0) During **prefilling** phase, $\mathbf{Q}$ is split into $T_Q=\lceil t_0/B_Q\rceil$ blocks and $T_{KV}=\mathbf{K}, \mathbf{V}$ are split into $\lceil t_0/B_{KV}\rceil$ along sequence dimension (rowwise) to fit to SRAM. 
1) In **decoding** phase $Q$ may be split into blocks of size $1$, of size equal to the number of generated tokens (**chunked decoding** or **speculative decoding**) or number of stacked tokens $g$ of Q-group in case of [**GQA**](#gqa). At the same time refilled KV cache is tiled on the go.
    > To follow the tradition of the previous denotations, in such cases index variable $i$ can be substituted with the "last" index $t$. However, for the sake of generality, $i$ is used here.

Then inside two nested loops - over blocks of $Q$ and $K,V$, the attention, calculated for the blocks $\mathbf{Q}_{\# i}:=[\mathbf{q}^T_{iB_Q},\dots,\mathbf{q}^T_{(i+1)B_Q-1}]^T$ and $\mathbf{K}_{\#j},\mathbf{V}_{\#j}$ (defined analagously) at each step $i,j$ with indexing over blocks (indicated using hash) and dropped normalisation term, looks like this:

<a id="eq-6"></a>

$$\mathbf{O}_{ij}= \overbrace{\mathop\mathrm{diag}^{-1}}^{\text{rowwise div.}}(\underbrace{\sum_{j''=1}^{j} \overbrace{\mathop\mathrm{rowsum}}^{\text{horiz. sum}}\mathop{\mathbf{exp}}(\mathbf{Q}_{\#i} \mathbf{K}_{\#j''}^\mathbf{T} - \mathbf{m}_{ij}\mathbf{1})}_{\mathbf{l}_{ij}})\displaystyle\sum_{j'=1}^j \left[\overbrace{\mathop{\mathbf{exp}}(\mathbf{Q}_{\#i} \mathbf{K}_{\#j'}^\mathbf{T} - \mathbf{m}_{ij}\mathbf{1})}^{\mathbf{P}_{ij'}} \  \mathbf{V}_{\#j'}\right] \in \mathbb{R}^{B_Q\times d} \tag{6}$$ 

where $\mathop{\mathbf{exp}}: \mathbb{R}^{B_Q\times B_{KV}} \rarr  \mathbb{R}^{B_Q\times B_{KV}}$ exponentiates its input matrix's entries independently; $\mathbf{l}_{ij}\in \mathbb{R}^{B_Q}$ is accumulated sum of block's sums of exponents; $\mathbf{m}_{ij}=\displaystyle\max_{j^*\le j}\mathop\mathrm{rowmax}(\mathbf{Q}_{\#i}\mathbf{K}_{\#j^*}^\mathbf{T})\in \mathbb{R}^{B_Q}$ is running rowmax up to block $\#j$; and $\mathbf{1}\equiv \mathbf{1}_{1\times B_{KV}}$ is a row-vector of ones. 

> The intuition behind this formula can be built upon parallels made with [**Eq. (5)**](#lazy-attention): the left term in the formula represents denominator (in vector form), while the sum on the right represents updatable attention sum in the matrix form.

These two sums over $j', j''=1...j$ are **computed recursively** by rescaling old computations and summing up each new contribution as follows, in the exat same manner as in the formula for lazy attention [above](#lazy-attention). If we denote the following blocked variables as follows:

updatable rowmaximum:

$$\mathbf{m}_i^{\text{upd}}=\mathop{\mathbf{max}}(\mathbf{m}_i, \mathbf{m}_{ij})\in \mathbb{R}^{B_Q}$$

rescaling and scaling factors:

$$\mathbf{r}_i= \mathop{\mathbf{exp}}(\mathbf{m}_i-\mathbf{m}_i^{\text{upd}});\ \mathbf{r}_{ij}= \mathop{\mathbf{exp}}(\mathbf{m}_{ij}-\mathbf{m}_i^{\text{upd}})$$

running sum of exponents:

$$ \mathbf{l}_{ij} =\mathbf{r}_i\ \mathbf{l}_{i, j-1} +  \mathbf{r}_{ij}\mathop\mathrm{rowsum}\mathop{\mathbf{exp}}(\mathbf{Q}_{\#i} \mathbf{K}_{\#j}^\mathbf{T} - \mathbf{m}_{ij}\mathbf 1)\in \mathbb{R}^{B_Q}$$

<a id="eq-7"></a>

Then the recurrent formula for updating $\mathbf{O}_{ij} \larr \mathbf{O}_{i,j-1}$ looks as 

$$\mathbf{O}_{ij} = \underbrace{\underbrace{\mathop\mathrm{diag}^{-1}(\mathbf{l}_{ij}) }_{\text{division by sum of exps}} [\overbrace{\mathop\mathrm{diag}(\mathbf{l}_{i,j-1})}^{\text{cancel prev. div.}}\mathbf{r}_{i} \mathbf{O}_{i,j-1} + \underbrace{\mathbf{r}_{ij} \mathbf{P}_{ij} \mathbf{V}_{\#j}}_{\text{new contribution}} ]}_{\text{on-chip calculations with only SRAM used}} \tag{7}$$

Finally, tracked statistics $\mathbf{l}_i$ and $\mathbf{m}_i$ are written to HBM, along with the output block $\mathbf{O}_{i, \text{ last }j}$.

The described steps are performed for the next (i+1)-th block of $Q$ matrix.

At the end of this algorithm, i.e. once all the Q- and KV-blocks were traversed, the output is exact attention $Attn(t)\equiv [\mathbf{O}^T_1,...]^T \equiv [\mathbf{a}^T_1,...,\mathbf{a}^T_t ]^T$ as in the formula given by [**Eq. (0)**](#attention).

</details>

### Different Flash Attention Kernel Versions
All the following versions of Flash Attention kernel (2,3,4) adopt the kernel for different generations of GPU by exploiting new arithmetic and parallelism capabilities of each generation. More details on it can be found [here](https://astralord.github.io/posts/transformer-inference-optimization-toolset/#flashattention--parallelism). 

#### Tile traversal
Most important from the algorithmic point of view was the second version - it swapped the outer and internal loops in the forward pass (and backward pass as well), so that the query blocks are traversed outside, and K/V blocks are traversed inside, as described in the algorithm above. Doing so allowed these optimisations:
- **Independence across query blocks** which allows to parallelize across **batch**, **heads**, and **decoded chunks** (in _speculative decoding_) or, _out of the scope of decoding context, sequence lenght_. This is especially important in the context of the two [structural optimisations](#optimization-of-kv-cache-structure) described above:
  - [**GQA**](#gqa): multiple <u>query blocks</u> (e.g. of size 1 in ordinary decoding) belongig to the query-heads within one GQA-group can be stacked together to reuse the same K/V tile loaded into SRAM/registers.
  - [**PagedAttention**](#pagedattention): <u>KV cache blocks</u>' size can be set to be equal to the PagedAttention's physical page size or its multiple (e.g. 16 or 16 tokens), alowing internal loop to load physical HBM page's content (these blocks) directly into on-chip SRAM by simply looking up from a page table.
- **Fewer intermediate HBM rewrites/delayed rescaling** by keeping Q's block statistics local, i.e. avoiding repeated writing to HBM, and reducing non-matmul operations.

#### Complexity and Speedups

While the algorithm still keeps quadratic computation complexity _wrt. length of a sequence_ $\mathcal{O}(t(t_0+t)d)$, Flash Attention significantly speeds up computations and reduces HBM access.

Combined with [GQA](#gqa) ($g>1$), batched inference and speculative decoding ($B_Q>1$), and $t_0+t\approx :T_{KV} B_{KV}=:L_{KV}$ the algorithm yields the following arithmetic intensity

$$\alpha\ \ \propto\ \ \frac{\overbrace{ B_Q\ \  b \ T_Q \ L_{KV}\ d}^{\text{FA-2 attn.}} \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ \ + \ \overbrace{b\ T_Q B_Q d^2 (1+g^{-1})}^{\text{\ \ projections}}}{\underbrace{\underbrace{g^{-1}\ b\ T_Q \ L_{KV}\ d}_{\text{KV Cache blocks}}\ \ + \underbrace{b\ T_Q B_{Q}\ d}_{Q\rarr O\text{ blocks}}}_{\text{FA-2 attn. throughputs}}+\ \ \ \ \ \ \ \ \ \ \ \ \ \underbrace{d^2 (1+g^{-1}) }_{\text{proj.weights} }} $$

For speculative decoding when all draft tokens fit in one query tile the expression simplifies ($T_Q=1,L_Q\equiv B_Q$). 

_Worth noticing that projections and FA-2 are actually performed by separate CUDA kernels, and the combined formula blurs the things if (and only if) one of them goes compute-bound, while the other one goes memory-bound (e.g. with large batch size ($b=256, B_Q=1$) **projection** becomes compute-bound). However, in this post we concentrate on memory-bound problems._

The intensity naturally splits into two work modes (assuming $L_{KV}\gg gB_Q$, i.e. $Q,O$ memory operations are neglegible):
- **Short context**: $L_{KV}b\ll (g+1)d\ \ \  \Longrightarrow\ \ \ \alpha\propto b B_Q$
- **Long context**: $L_{KV}b\gg (g+1)d\ \ \  \Longrightarrow\ \ \ \alpha\propto g B_Q$

Example:
Assume a model has $d=4096, g=8$. Then with batch size $b=1$ projections dominate attention up to $(g+1)d\approx 37$ k tokens, while with $b=16$ KV cache takes over by $2.3$ k tokens. Once the context is pushed up to 128k or 1M, the only resort for increase of arithmetic intensity is targeting $L_{KV}$ via block-sparse decoding ([Quest](#quest) or [SeerAttention-R](#seerattention-r)).
### Long Context
Even though FA removes the $\mathcal{O}(L^2)$ memory wall by never materialising score and attention matrices in HBM and allows large contexts (128k+) possible, it still hits 4 major problems:

0. **Prefill**: attention scales quadratically _wrt. sequence length_, meaning it overtakes projection at large contexts (delaying time-to-first-token to blow up).
1.  **Decoding capacity and memory bandwidth bottlenecks**: purely bandwidth-bound as $\alpha\propto g B_Q$.
2.  **Decoding parallelism collapse**: autoregressive setting sets $T_Q=1$, while huge KV cache forses $b\approx 1$, while GQA reduces $g$. **FlashDecoding** patches this occupancy drop by adding a fourth parallel dimension—splitting the long KV cache across multiple thread blocks and merging their partial outputs with one **extra online-softmax (m, l) reduction kernel**.
3. Once the generated sequence exceeds one GPU's VRAM, it has to be sharded across multiple GPUs (e.g. **RingAttention**), causing massive latency in the context of bandwidth-bound decoding.

<div style="break-after: page;"></div>

# Long Context
even if you can compute exact attention at 128k–1M tokens, positional encodings break down and softmax probability mass dilutes across hundreds of thousands of tokens \rightarrow
## Positional Embeddings

Problem with the standard PE...

Traditional **positional encoddings (PE)**, , **add** positional information directly to the tokens' embeddings right before projection matrices ($\mathbf{W}_Q, \mathbf{W}_K, \mathbf{W}_V$) map the embeddings into query, key and value representations.


<details>
  <summary>
    <b>Formally</b>
    <span class="icon"></span>
  </summary>
Given sequence of embeddings of a sequence of tokens $\{\mathbf{e}_t\}$, positional embeddings $\{\mathbf{p}_t\}$ are added to the embeddings **bfore** they are fed into projection:

$$\mathbf{e}_t \rarr \mathbf{e}_t + \mathbf{p}_t \in \mathbb{R}^{1\times d}$$

where row-vector of positional embeddings is defined (reordered) as:
$$\mathbf{p}_t=\begin{bmatrix}\ \cos \theta_1t,\ \sin \theta_1 t, \dots,\ \cos \theta_{d/2}t,\ \sin \theta_{d/2}t\end{bmatrix} \in \mathbb{R}^{1 \times d}$$

and $\theta_k=\frac{1}{10000^{2k/d}}$ - positional frequency, where $10000$ is called _base_.

</details>
<p>

Even though this formulation allows for incorporating the information about <u>relative distances between tokens in the sequence</u>:



<details>
  <summary style="text-indent: 40%;">
    <b>... Proof ...</b>
    <span class="icon"></span>
  </summary>


> The definition of PE has two nice **invariance** properties we are interested into:
> 1) The relative distance between tokens $\tau_t$ and $\tau_{s}$ is the same as between $\tau_{t-h}$ and $\tau_{s-h}$: 
> 
> $$\lVert \mathbf{p}_t - \mathbf{p}_{s}\rVert \equiv \lVert \mathbf{p}_{t-h} - \mathbf{p}_{s-h}\rVert$$
> 
> 2) Their dot product is invariant: 
> 
> $$\langle \mathbf{p}_t, \mathbf{p}_{s}\rangle \equiv \langle \mathbf{p}_{t-h},\mathbf{p}_{s-h}\rangle$$
>
> 
> Let's focus on the first one.
>
> Firstly it's necessary to establish that "-h" offset acts as an individual rotation of each pair of coordinates $\forall k=\overline{1,d/2}$. Taking into account row-like nature of the vectors, one obtains:
> $$\begin{bmatrix}\cos \theta_k(t-h)\\\sin\theta_k (t-h) \end{bmatrix}^T        \equiv \begin{bmatrix}\cos\theta_k t\cos\theta_k h + \sin\theta_k h\sin\theta_k t\\ \sin\theta_k t\cos\theta_k h - \sin\theta_k h\cos\theta_k t\end{bmatrix}^T       \equiv \Bigg[\underbrace{\begin{bmatrix}\cos\theta_k h&&-\sin\theta_k h\\\sin \theta_k h &&\cos \theta_k h \end{bmatrix}}_{\mathbf{R}_{\theta_k h} \text{ - rotation on angle} +\theta_k h\text{ operator}} \begin{bmatrix}\cos \theta_k t\\ \sin\theta_k t\end{bmatrix}\Bigg]^T
$$
>> _Following the tradition outlined before, $\tau_t$ is the last generated token at the moment $t$, thus offset is negative. However, this is only conventional._
>
> Since each such operator is a rotation matrix, it's **orthogonal**, that is it's preserves norms and angles, hence
>
> $$\displaystyle\left\lVert \mathbf{R}_{\theta_k h}\left( \begin{bmatrix}\cos \theta_k t \\\sin\theta_k t\end{bmatrix} - \begin{bmatrix}\cos \theta_k s\\\sin\theta_k s\end{bmatrix}\right) \right\rVert        \equiv \displaystyle\left\lVert \begin{bmatrix}\cos \theta_k t \\\sin\theta_k t\end{bmatrix} - \begin{bmatrix} \cos \theta_k s \\ \sin\theta_k s\end{bmatrix} \right\rVert \tag{*}$$
> Since each such rotation matrix acts on an individual pair of coordinates, the whole action of them together can be represented by their diagonal composition 
> $$\mathbf{R}_{\Theta, h} = \mathop\mathrm{diag}[\mathbf R_{\theta_1 h}, \dots, \mathbf R_{\theta_{d/2} h}] \in \mathbb R^{d\times d}$$ - this matrix is also orthogonal and rotates each $k$-th pair of coordinates of $\mathbf p$ vector. Hence it preserves norms and angles:
> $$\lVert \mathbf{p}_{t-h} - \mathbf{p}_{s-h}\rVert \equiv \lVert \mathbf R_{\Theta, h}(\mathbf{p}_t - \mathbf{p}_{s})\rVert \equiv \lVert \mathbf{p}_{t} - \mathbf{p}_{s}\rVert$$
> <!--  Alternative last step:: Finally, since both distances $\lVert \mathbf{p}_ - \mathbf{p}_{s}\rVert$ and $\lVert \mathbf{p}_{t-h} - \mathbf{p}_{s-h}\rVert$ can be decomposed into sum of pair distance terms (*) (right and left respectively) over $k=1,...,d/2$, the original distances are equal as the sums of equal components. -->
> **QED**.
> 
> The second statement can be proved in the same manner.
>
> **Remark:**
>> Introduced operator $\mathbf R_{\Theta, h}$ applied to any position translates it into token's $-h$ position, while $\mathbf R_{\Theta, h}^T$ translates it into position $+h$. The RoPE paper uses column-vectors, and thus in the context of RoPE these matrices work vice versa - through transposition, which will be indicated by $T$ at the top of operator. 
>> This allows to reformulate any position sum or difference as 
>>
>> $$\mathbf R_{\Theta, h-s}\equiv \mathbf R_{\Theta, h}\mathbf R^T_{\Theta, s} \equiv (\mathbf R^T_{\Theta, h}\mathbf R_{\Theta, s})^T \equiv \mathbf R^T_{\Theta, s-h}$$
>
</details>
<p>


this information is later diluted by **arbitrarily learnt** projection matrices  $\mathbf{W}_Q, \mathbf{W}_K$ and slips out from the dot product inside softmax, skewing attention scores.

<details>
  <summary>
    <b>Formally</b>
    <span class="icon"></span>
  </summary>

<!-- Let's tokens rowwise as $\mathbf{E}\in \mathbb R^{N\times d}$, and their corresponding positional encoding vectors as $\mathbf{P}\in \mathbb{R}^{N\times d}$. -->
<!-- $$(\mathbf{E}+\mathbf{P})\mathbf{W}_Q \mathbf{W}_K^T(\mathbf{E}+\mathbf{P})^T
=\mathbf{W}_Q(\mathbf{E}\mathbf{E}^T + \mathbf{E}\mathbf{P}^T + \mathbf{P}\mathbf{E}^T + \mathbf{p}_t\mathbf{p}_{s}^T)\mathbf{W}_K^T$$ -->

>If we consider pair of tokens such that $\tau_t$, which queries token $\tau_{s}$ as a key, inside the softmax operation one has: 
>
>$$\overbrace{(\mathbf{e}_t+\mathbf{p}_t)\mathbf{W}_Q}^{\mathbf{q}_t} \cdot(\overbrace{(\mathbf{e}_{s}+\mathbf{p}_{s})\mathbf{W}_K }^{\mathbf k_{s}})^T = (\mathbf{e}_t+\mathbf{p}_t)\mathbf{W}_Q \mathbf{W}_K^T(\mathbf{e}_{s}+\mathbf{p}_{s})^T$$
>
> Since projection matrices $\mathbf{W}_Q, \mathbf{W}_K$ are arbitrary, their product $\mathbf{W}_Q \mathbf{W}_K^T$ is generally not an orthogonal matrix, and thus does not preserve relative distances and dot products, that is
>
>$$\mathbf{p}_{t-h}\mathbf{W}_Q \mathbf{W}_K^T\mathbf{p}^T_{s-h} \equiv \mathbf{p}_t \mathbf R_{\Theta,h}\mathbf{W}_Q \mathbf{W}_K^T\mathbf R_{\Theta,h}^T\mathbf{p}^T_{s} \ne \mathbf{p}_{t}\mathbf{W}_Q \mathbf{W}_K^T\mathbf{p}^T_{s}$$
>
> and, consequently,
> 
>$$\lVert \mathbf{p}_{t-h}\mathbf{W}_Q - \mathbf{p}_{s-h}\mathbf{W}_K\rVert \equiv \lVert \mathbf{p}_t\mathbf R_{\Theta,h}\mathbf{W}_Q - \mathbf{p}_{s}\mathbf R_{\Theta,h}\mathbf{W}_K\rVert \ne \lVert \mathbf{p}_{t}\mathbf{W}_Q - \mathbf{p}_{s}\mathbf{W}_K\rVert$$
>
</details>



<div style="break-after: page;"></div>

### RoPE

**<u>Rotary</u> Positional Embeddings (RoPE)**, introduced in [_"RoFormer: Enhanced Transformer..."_ (Su et al., 2021)](https://arxiv.org/abs/2104.09864), and now being standard positional embedding, solve the above mentioned problem by applying rotation operator <u>after</u> projection matrices by <u>multiylying</u> the resulting vectors instead of adding the positional information.

> "RoPE enables valuable properties, including the flexibility of sequence length, decaying inter-token dependency with increasing relative distances, and the capability of equipping the linear self-attention with relative position encoding
> ...
> RoPE naturally incorporates relative position information through rotation matrix ($R_{\Theta,t-s}^T$) product instead of altering terms in the expanded formulation of additive position encoding when applied with self-attention" 
> _**Su et al., 2021**_

Applying RoPE to self-attention in softmax for tokens $\tau_t, \tau_s$ as above, one obtains:

$$\mathbf q_t \mathbf k_{s}^T = (\mathbf e_t \mathbf W_Q) \underbrace{\mathbf R_{\Theta,t}^T\mathbf R_{\Theta,s}}_{\text{applied after projection}}(\mathbf e_s\mathbf W_K)^T = \mathbf e_t \mathbf W_Q \mathbf R_{\Theta,t-s}^T\mathbf W_K^T \mathbf e_s^T$$

Obviously, in such formulation, relative position information, injected into attention scores, is invariant wrt. any index and depends only on the offset $o=k-s$.
> _**Note:**_ $R_{\Theta,\cdot}$ _matrix, referenced to as a **rotary matrix** in the paper, was introduced in the proof above._




<div style="break-after: page;"></div>

### LongRoPE

Previous generation of LLMs suffered from limited context windows. The traditional approaches such as fine-tuning on longer texts allowed for extending it up to 128k, but further extension up to the modern 1M standards faced several obstacles: 
- Untrained new position indices (e.g. extending from 4k to 1M would introduce more than 90% of new positions)
- Fine-tuning requires very long texts of corresponding texts, which number is limited.
- ​Most importantly, when extending to extremely long context windows, attention becomes dispersed as probability mass spreads thinly across numerous token positions (while _LongRoPE_ addresses this with empirical attention scaling as described below, it can also be mitigated structurally by **sparse attention** methods such as _Quest_ and _SeerAttention-R_, which restrict softmax to only the most salient KV blocks — discussed in the next section).

Introduced in ["LongRoPE: Extending LLM Context..." (Ding et al., 2024)](https://arxiv.org/abs/2402.13753), **LongRoPE** is a context window extension method that solves these problems, by adjusted blending of **positional interpolation and extrapolation**, which consists of the following phases:

0) **Repeated every phase**:
   1) **Positional Extrapolation** - first $(\hat n-1)$ frequencies $\theta_k$ (i.e. the highest) are left intact, preserving exact, undistorted **attention sinks** and local syntax in the immediate context window.
   2) **Positional Interpolation** - rescales frequencies $\theta_k$ in the rotary matrix submatrices per each cos-sin $k$-th pair by individual factor $\lambda_k>1$, $k=\overline{\hat n,d/2}$.
   3) Monotonicity constraint $\lambda_k\le\lambda_{k+1}$ ensures higher frequencies remain almost intact while lower frequencies shrink more, allowing more uniform distribution of final frequencies along $2\pi$.
1) **Evolutionary Search (ES) (1)** across tuples of initial number of the initial token positions that remain unscaled $\hat n$ and the tuple of scaling coefficients $\lambda = (\lambda_k)$.
   1) initial candidates - heuristically defined parameters-tuples (e.g. YaRN)
   2) searching for tuples for an intermediate target window of 128k and 256k
   3) fine-tuning LLM for 1k steps at 256k
2) **ES (2)** of the parameters to extend fine-tuned model's window x8 up to 2048k tokens without further fine-tuning.
3) **Adjustment phase - ES (3)** - scaling _down_ of the fine-tuned 256k model to 4k and 8k to mitigate positional interpolation.
4) **Inference mode** dynamically switches found tuples depending on the context length. 

This method is a model-specific, so in order to extend a model's window one must run it through the described pipeline. The described algorithm ... See the paper for more details.

### Attention Sinks
**Attention sinks** (described in [StreamingLLM paper (Xiao et al., ICLR 2024)](https://proceedings.iclr.cc/paper_files/paper/2024/hash/5e5fd18f863cbe6d8ae392a93fd271c9-Abstract-Conference.html)) are specific initial tokens in a sequence (most notably the very first token, such as `<bos>`, or initial punctuation/newline tokens) that consistently receive disproportionately massive attention scores from almost all subsequent tokens across layers, even and especially when those initial tokens carry almost no semantic meaning.

When a query token $q_t$ does not need strong information from any specific past content token (i.e., the attention head wants to perform a near-no-op), it still has to put its probability mass somewhere, and the first `NOOP` token (beginning of the sequence) is the most appropriate place as it has no semantic connection to any token in the sequence (that is $\lVert \mathbf v_{sink}\rVert \approx 0$).

Attention Sinks are especially important in the KV cache reduction techniques (sliding window, sparse attention), as dropping them from KV cache distorts already established softmax distributions as all subsequent tokens lose their softmax dump target and redistribute that probability mass randomly across content tokens.

# Sparse Attention

Block-sparse decoding methods - both Quest and SeerAttention-R - restrict the softmax computation to only the top-k selected 
...
## Quest
heuristically selects relevant KV cache pages based on upper bound estimation of attention scores for each page in KV cache.
### Attention Sinks
## SeerAttention-R
Trains AttnGate-s to catch the most important KV blocks corresponnding to model's actual activations of KV cache.
### Original Seer Attention
Concentrates on prefilling (thus B_Q>1), while -R concentrates on decoding (B_Q=1)
### 1.
### Inference
-R only updates its K Compression Cache once every B_K = 64 newly generated tokens, and always forces the last incomplete KV block to be selected so recent tokens are never missed.


# Further Optimizations
Speculative decoding, ...
# Complete Puzzle
diagram



PagedAttn + GQA + -> FA || Seer 
RoPE - LongRoPE - SeerAttn
# References & Further reading
References to the papers which ideas were represented during the course of this blog-post were given in the sections were they were introduced.

The following blog-posts provide a systematic introduction to the context of this blog-post and served as inspiration when I was writing this post, so a reader is encouraged to read them through to grasp a deeper understanding of the topic:

0. [**KV Cache & Flash Attention**](https://kvcache.cobanov.dev/), a blog of Mert Kabanov. This is a <u>high-level overview</u> of LLM inference optimisation techniques with nice visualisations.
1. [**Transformer Inference Optimization Toolset**](https://astralord.github.io/posts/transformer-inference-optimization-toolset/), _AstraBlog_/Aleksandr Samarin. This is <u>in-depth review</u> of **arithmetic intensity** of attention computations, **Flash-Attention** and other attention techniques and their arithmetic memory-access/FLOPS tradeoffs.
